#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <esp_partition.h>
#include <esp_flash.h>
#include <Preferences.h>
#include <esp_timer.h>
#include "task_page.h"

#include "protocol.h"
#include "signal_preview.h"

constexpr uint8_t ECG = 1, GSR = 2, LED = 38, BUTTON = 0;
constexpr uint32_t OLD_MAGIC = 0x32505342; // BSP2, before warning cues
constexpr uint32_t MAGIC = 0x33505342; // BSP3
constexpr size_t DATA_OFFSET = 4096;
struct Sample { uint32_t us; uint16_t ecg, gsr; };
struct Event { uint32_t us, code; };
struct Header {
    uint32_t magic, count, eventCount, longestWriteUs;
    Event events[EVENT_COUNT];
    uint32_t syncMagic;
    char syncId[17];
};
constexpr uint32_t SYNC_MAGIC = 0x31434e53; // SNC1 extension in reserved header space.
static_assert(sizeof(Sample)==8 && offsetof(Header,syncMagic)==384 && sizeof(Header)<DATA_OFFSET, "Unexpected file layout");
enum Mode { Ready, Scheduled, Running, Saved, Locked, Fault };
Mode mode = Locked;
Header h{};
const esp_partition_t *part;
WebServer server(80);
String wifiKey;
String bootId, requestId;
int64_t startAtMs = 0;
bool radioOff = false;
Sample buffer[64];
size_t used = 0, offset = DATA_OFFSET;
uint32_t startUs, nextSlot;
int previousBlock = -1;
unsigned previousPrompt = 0;
int warnedBlock = -1;
enum Light { Off, Blue, Amber, Green, Purple, Red, Cyan };
void light(Light c) {
    static int last = -1;
    if (last == c) return;
    last = c;
    static const uint8_t rgb[][3] = {{0,0,0},{0,0,22},{25,9,0},{0,22,0},{15,0,15},{30,0,0},{0,24,24}};
    rgbLedWrite(LED, rgb[c][0], rgb[c][1], rgb[c][2]);
}
void fault(const char *msg) {
    Serial.println(msg);
    mode = Fault;
    light(Red);
}
bool flushSamples() {
    if (!used) return true;
    const uint32_t before = micros();
    const size_t bytes = used * sizeof(Sample);
    if (esp_partition_write(part, offset, buffer, bytes) != ESP_OK) {
        fault("Sample write failed; session incomplete."); return false;
    }
    h.longestWriteUs = max(h.longestWriteUs, uint32_t(micros()-before));
    offset += bytes;
    used = 0;
    return true;
}
void download() {
    if (mode != Saved) { server.send(409,"text/plain","Recording is not ready."); return; }
    size_t remaining = DATA_OFFSET + h.count * sizeof(Sample);
    const String filename=(h.syncMagic==SYNC_MAGIC && h.syncId[16]=='\0')
        ? String("biosens-pilot12-")+h.syncId+".bin" : String("biosens-pilot12.bin");
    server.sendHeader("Content-Disposition","attachment; filename="+filename);
    server.setContentLength(remaining);
    server.send(200,"application/octet-stream","");
    auto &client = server.client();
    static uint8_t data[4096];
    size_t pos = 0;
    while (remaining && client.connected()) {
        const size_t bytes = remaining < sizeof(data) ? remaining : sizeof(data);
        if (esp_partition_read(part,pos,data,bytes)!=ESP_OK || client.write(data,bytes)!=bytes) {
            client.stop(); return;
        }
        remaining -= bytes;
        pos += bytes;
    }
}
void openNetwork() {
    if (!WiFi.softAP("BioSens-Pilot12",wifiKey.c_str())) { fault("Wi-Fi failed; reset to retry download."); return; }
    server.begin();
}
void ready() {
    requestId = "";
    startAtMs = 0;
    radioOff = false;
    mode = Ready;
    light(Purple);
    openNetwork();
}
void serve() {
    mode = Saved;
    light(Green);
    openNetwork();
    Serial.printf("Saved %lu/%lu samples. Download on BioSens-Pilot12: http://192.168.4.1/download\n",h.count,PLANNED);
}
void arm() {
    WiFi.mode(WIFI_OFF);
    light(Off);
    if (esp_partition_erase_range(part,0,part->size)!=ESP_OK) { fault("Erase failed."); return; }
    // Flash reads back as all ones when erased. Check the entire recording area.
    alignas(4) static uint32_t erased[512];
    for (size_t pos=0; pos<part->size; pos+=sizeof(erased)) {
        if (esp_partition_read(part,pos,erased,sizeof(erased))!=ESP_OK) {
            fault("Erase verification read failed."); return;
        }
        for (auto word:erased) if (word!=UINT32_MAX) {
            fault("Erase verification found remaining data."); return;
        }
    }
    for (int i=0; i<3; ++i) {
        light(Cyan); delay(220); light(Off); delay(220);
    }
    ready();
}
void mark(uint32_t t, unsigned code) {
    if (h.eventCount < EVENT_COUNT) h.events[h.eventCount++] = {t,code};
}
void recordTick() {
    uint32_t t = micros()-startUs;
    if (t >= DURATION) {
        mark(t,7);
        if (!flushSamples()) return;
        h.magic = MAGIC;
        if (esp_partition_write(part,0,&h,sizeof(h))!=ESP_OK) { fault("Header write failed."); return; }
        serve(); return;
    }
    int block = t / BLOCK;
    unsigned prompt = promptAt(t);
    bool pulse = prompt && (t % CUE < PULSE);
    const bool warning = warningAt(t);
    Light color = prompt ? (pulse ? Green : Amber) : Blue;
    if (warning) {
        // Begin with an off edge so the change from steady blue is immediate.
        color = ((t % BLOCK - (BLOCK - WARNING)) / HALF_BLINK) % 2 ? Blue : Off;
    }
    light(color);
    uint32_t cueTime = micros()-startUs;
    if (block != previousBlock) { mark(cueTime,1+block); previousBlock = block; }
    if (warning && block != warnedBlock) { mark(cueTime,11+block/2); warnedBlock = block; }
    if (pulse && prompt != previousPrompt) { mark(cueTime,100+prompt); previousPrompt = prompt; }
    t = micros()-startUs;
    uint32_t slot = t / PERIOD;
    if (slot < nextSlot || slot >= PLANNED) return;
    nextSlot = slot + 1;
    // Both ADC channels are read sequentially in this frame, ECG first.
    buffer[used++] = {t, uint16_t(analogRead(ECG)), uint16_t(analogRead(GSR))};
    ++h.count;
    if (used == sizeof(buffer)/sizeof(buffer[0])) flushSamples();
}
bool eraseWindowOpen = false;
bool releasedSinceBoot = false;
bool confirmingErase = false;
uint32_t eraseWindowStart, heldSince;

void offerEraseAfterRestart() {
    eraseWindowOpen = true;
    eraseWindowStart = millis();
    Serial.println("To clear storage, hold BOOT for 2 seconds within 15 seconds of restart, then release.");
}
void checkEraseButton() {
    const uint32_t now = millis();
    if (!eraseWindowOpen) return;
    if (now - eraseWindowStart >= 15000) {
        eraseWindowOpen = false;
        return;
    }
    if (digitalRead(BUTTON)==HIGH) {
        releasedSinceBoot = true;
        if (confirmingErase && now - heldSince >= 2000) {
            eraseWindowOpen = false;
            if (mode==Saved) server.stop();
            arm();
        }
        confirmingErase = false;
    } else if (releasedSinceBoot && !confirmingErase) {
        confirmingErase = true;
        heldSince = now;
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(BUTTON,INPUT_PULLUP);
    analogReadResolution(12);
    analogSetPinAttenuation(ECG,ADC_11db);
    analogSetPinAttenuation(GSR,ADC_11db);
    WiFi.mode(WIFI_OFF);
    Preferences prefs;
    if (!prefs.begin("pilot12",false)) { fault("Cannot open Wi-Fi settings."); return; }
    wifiKey = prefs.getString("key","");
    if (wifiKey.isEmpty()) {
        char key[17];
        snprintf(key,sizeof(key),"%08lx%08lx",(unsigned long)esp_random(),(unsigned long)esp_random());
        wifiKey=key;
        if (!prefs.putString("key",wifiKey)) { fault("Cannot save Wi-Fi settings."); return; }
    }
    prefs.end();
    Serial.printf("Pilot Wi-Fi password: %s\n",wifiKey.c_str());
    uint32_t physical = 0;
    part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA,ESP_PARTITION_SUBTYPE_ANY,"pilot");
    if (esp_flash_get_physical_size(nullptr,&physical)!=ESP_OK || physical < 0x800000 ||
        !part || part->size < DATA_OFFSET + PLANNED*sizeof(Sample)) {
        fault("Check 8 MiB flash and pilot partition table."); return;
    }
    bootId = String(esp_random(),HEX);
    server.on("/",HTTP_GET,[]{
        server.sendHeader("Cache-Control","no-store");
        if(mode==Saved) { server.send(200,"text/html","<h1>Pilot saved</h1><a href='/download'>Download ECG, GSR and cues</a>"); return; }
        server.sendHeader("Location","/pilot"); server.send(302);
    });
    server.on("/pilot",HTTP_GET,[]{
        server.sendHeader("Cache-Control","no-store");
        server.send_P(200,"text/html; charset=utf-8",TASK_PAGE);
    });
    server.on("/clock",HTTP_GET,[]{
        const char* state = mode==Ready ? "ready" : (mode==Saved ? "saved" : "scheduled");
        char reply[144];
        snprintf(reply,sizeof(reply),"{\"boot\":\"%s\",\"state\":\"%s\",\"ms\":%lld}",
            bootId.c_str(),state,(long long)(esp_timer_get_time()/1000));
        server.sendHeader("Cache-Control","no-store");
        server.send(200,"application/json",reply);
    });
    server.on("/preview", HTTP_GET, []{
        if (mode != Ready) {
            server.send(409, "text/plain", "Preview is available when the recorder is ready.");
            return;
        }
        signalPreview::serve(server, ECG, GSR);
    });
    server.on("/start",HTTP_POST,[]{
        const String id=server.arg("id");
        if (server.arg("boot")!=bootId || id.length()!=16 || strspn(id.c_str(),"0123456789abcdef")!=16 ||
            (mode!=Ready && !(mode==Scheduled && id==requestId))) {
            server.send(409,"text/plain","Board is busy, restarted, or has a saved recording."); return;
        }
        if(mode==Ready){
            signalPreview::stop();
            requestId=id;
            startAtMs=esp_timer_get_time()/1000+6000;
            mode=Scheduled;
        }
        char reply[64];
        snprintf(reply,sizeof(reply),"{\"start_ms\":%lld}",(long long)startAtMs);
        server.sendHeader("Cache-Control","no-store");
        server.send(200,"application/json",reply);
    });
    server.on("/download",HTTP_GET,download);
    if (esp_partition_read(part,0,&h,sizeof(h))!=ESP_OK) { fault("Cannot read header."); return; }
    if ((h.magic==MAGIC || h.magic==OLD_MAGIC) && h.count && h.count<=PLANNED && h.eventCount<=EVENT_COUNT) { serve(); offerEraseAfterRestart(); return; }
    // A previous bench log, interrupted session or other partition may occupy this area.
    // Check the whole region before automatically allowing a first recording.
    alignas(4) static uint32_t words[512];
    for (size_t pos=0; pos<part->size; pos+=sizeof(words)) {
        if (esp_partition_read(part,pos,words,sizeof(words))!=ESP_OK) { fault("Cannot check storage."); return; }
        for (auto w:words) if (w!=UINT32_MAX) {
            mode=Locked; light(Red); Serial.println("Occupied storage; preserve it unless you intend to discard it."); offerEraseAfterRestart(); return;
        }
    }
    ready();
}
void beginRecording(uint32_t originUs) {
    h={}; nextSlot=0; used=0; offset=DATA_OFFSET; previousBlock=-1; previousPrompt=0; warnedBlock=-1;
    if(requestId.length()){
        h.syncMagic=SYNC_MAGIC; requestId.toCharArray(h.syncId,sizeof(h.syncId));
    }
    startUs=originUs; mode=Running; recordTick();
}
void loop() {
    if (mode==Running) { recordTick(); return; }
    if (mode==Saved || mode==Ready) server.handleClient();
    if (mode==Ready) signalPreview::stopIfIdle();
    if (mode==Saved || mode==Locked || (mode==Fault && eraseWindowOpen)) checkEraseButton();
    if(mode==Ready && digitalRead(BUTTON)==LOW){
        delay(30);
        if(digitalRead(BUTTON)!=LOW) return;
        signalPreview::stop();
        server.stop(); WiFi.mode(WIFI_OFF);
        while(digitalRead(BUTTON)==LOW) delay(2);
        beginRecording(micros()); return;
    }
    if(mode==Scheduled){
        const int64_t untilUs=startAtMs*1000-esp_timer_get_time();
        if(!radioOff && untilUs>2000000){ server.handleClient(); }
        else if(!radioOff){ server.stop(); WiFi.mode(WIFI_OFF); radioOff=true; }
        if(radioOff && esp_timer_get_time()>=startAtMs*1000){
            beginRecording(uint32_t(startAtMs*1000)); return;
        }
    }
    delay(1);
}
