"""Read a downloaded BioSens 12-minute recording. Uses only Python's standard library."""
import argparse
import csv
import struct
from pathlib import Path

BLOCK_US = 120_000_000
PERIOD_US = 2_000
PLANNED = 360_000
BLOCK_NAMES = ["rest_1", "activity_1", "rest_2", "activity_2", "rest_3", "activity_3"]
FRAME = struct.Struct("<IHH")


def expected_events(warnings=True):
    schedule = {}
    for block, name in enumerate(BLOCK_NAMES):
        start = block * BLOCK_US
        schedule[block + 1] = (name, start)
        if block % 2:
            if warnings:
                schedule[11 + block // 2] = (f"{name}_warning", start - 5_000_000)
            for index in range(12):
                number = 12 * (block // 2) + index + 1
                schedule[100 + number] = (f"{name}_prompt_{index + 1:02}", start + index * 10_000_000)
    schedule[7] = ("end", 6 * BLOCK_US)
    return schedule


def export(path, destination):
    data = path.read_bytes()
    if len(data) < 4096:
        raise ValueError("Incomplete header")
    magic, count, event_count, max_write = struct.unpack_from("<4I", data)
    schedule = expected_events(warnings=magic == 0x33505342)
    if magic not in (0x32505342, 0x33505342) or not 0 < count <= PLANNED or event_count > len(schedule):
        raise ValueError("Unexpected pilot header")
    if len(data) != 4096 + count * FRAME.size:
        raise ValueError("Download incomplete or wrong file size")
    events = list(struct.iter_unpack("<II", data[16:16 + 8 * event_count]))
    observed = [code for _, code in events]
    ordered = sorted(schedule, key=lambda code: schedule[code][1])
    if len(set(observed)) != len(observed) or any(code not in schedule for code in observed):
        raise ValueError("Unexpected or duplicate marker")
    previous_slot = -1
    for us, ecg, gsr in FRAME.iter_unpack(memoryview(data)[4096:]):
        slot = us // PERIOD_US
        if not previous_slot < slot < PLANNED or max(ecg, gsr) > 4095:
            raise ValueError("Invalid sample timing or ADC count")
        previous_slot = slot
    destination.mkdir(parents=True, exist_ok=False)
    with (destination / "events.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["event", "actual_us", "scheduled_us"])
        for us, code in events:
            name, planned = schedule[code]
            writer.writerow([name, us, planned])
    with (destination / "samples.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["slot", "elapsed_us", "ecg_adc", "gsr_adc"])
        for us, ecg, gsr in FRAME.iter_unpack(memoryview(data)[4096:]):
            writer.writerow([us // PERIOD_US, us, ecg, gsr])
    print(f"Saved {count}/{PLANNED} frames. Missing slots: {PLANNED-count}.")
    print(f"Average frame rate: {count/720:.2f} Hz. Longest flash write: {max_write} us.")
    print(f"Event sequence: {'complete' if observed == ordered else 'inspect events.csv'}.")
    if events:
        print(f"Largest event timing difference: {max(abs(us-schedule[code][1]) for us, code in events)} us.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path)
    parser.add_argument("output", type=Path, help="New folder for samples.csv and events.csv")
    args = parser.parse_args()
    export(args.recording, args.output)
