# MLBSA Stress ECG

An ESP32-S3 records ECG from an AD8232 and skin response from a Grove GSR sensor during rest and three browser games. The board saves paired samples in flash during recording. After the run, download the board's binary recording and the browser's game event CSV.

## Repository layout

| File or folder | Purpose |
| --- | --- |
| `BioSens M2 Pilot/` | PlatformIO firmware, partition settings and build scripts |
| `BioSens task session/triple_games.html` | Browser interface embedded in the firmware at build time |
| `acquisition.py` | Reads the downloaded files (or fetches the recording from the board), matches the session IDs, checks timing, stores the metadata and draws a quick-look plot |
| `preprocessing.py` | Filters ECG and GSR, detects R-peaks, screens signal quality and computes features for each rest and game block |
| `requirements.txt` | Python analysis dependencies |

## Build the firmware

Open **BioSens M2 Pilot** in VS Code with PlatformIO and select **Build**. The build script reads the HTML from the sibling **BioSens task session** folder. Keep the two folders next to each other at the repository root.

## Open the session page

The same HTML file works in two modes.

- **With the ESP32** — Join **BioSens-Pilot12** while the board is ready and open [the pilot page](http://192.168.4.1/pilot). Scroll to **Live sensor check** for filtered ECG, detected beats, BPM and Grove GSR. The preview needs a connection to the board.
- **Opening the HTML file directly** — You can try the games and both questionnaires offline. The live plots stay hidden and the board does not record.

Choose **Pre-session questionnaire** before starting. The form can capture BPM when the preview has a clear reading. Return to setup and start the session. After the games, complete the post-session questionnaire and download the CSV to save the responses and game events. Download the ECG and GSR recording separately from the board.

### Reproduce a full pilot session

1. Use the board with this firmware and open the pilot link above over its Wi-Fi. Opening the downloaded HTML directly starts the selected sequence immediately, even when connected to the board network.
2. Use a fresh test code. Select **Two steps**, 10 seconds per arithmetic question and 3 seconds per Stroop word. For a common pilot setup choose arithmetic → Stroop → falling targets and **1 second per fall**. The page defaults to 1.8 seconds. Game order also varied.
3. Check the preview and complete the pre-session form. Look for **Start games and recording**. If the button says **Start session**, you are in standalone mode.
4. Click once. The board schedules the start 6 seconds ahead. Look for **ESP32 start confirmed** and a countdown. Keep the tab visible while Wi-Fi turns off. The countdown is outside the 12 minutes.
5. The first 2 minutes are rest. Each of the three games lasts 2 minutes and follows its own 2-minute rest. After the last game, finish the post-session form, save the CSV and reconnect to the board for the binary file.

## Run the analysis on the M2 pilot

Use Python 3.12. Run these commands from the repository root.

Windows (PowerShell):

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe acquisition.py
.\.venv\Scripts\python.exe preprocessing.py
```

macOS or Linux:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python acquisition.py
.venv/bin/python preprocessing.py
```

### Input

Place the course group's private recordings in `data/raw/`. Each session has two files that share the same name:

| File | Content |
| --- | --- |
| `<participant>_<protocol>_<date>.bin` | Board recording, for example `P02_triple_2026-12-11.bin` |
| `<participant>_<protocol>_<date>_game.csv` | Game log of the same session (optional) |

Keep `data/` in the approved local environment and out of Git. The scripts never change the `.bin` and `.csv` files.

### 1. `acquisition.py`

Checks the sampling rate, timing jitter, lost samples and ADC limit hits, and compares the session IDs of the two files. It stops for a recording if the IDs differ. For each recording it writes:

- `data/raw/<name>_meta.json` with participant code, date, sampling rate, channels, sensor placement, protocol phases and timing checks. Placement and notes in the `manual` part are filled in by hand and kept on a repeat run.
- `data/processed/<name>/quicklook.png` with the raw ECG and GSR.

To fetch a new recording, join the board's Wi-Fi and run `acquisition.py --download <name>`.

### 2. `preprocessing.py`

Applies the same steps and parameters to every recording:

- **ECG:** 0.5–40 Hz band-pass and 50 Hz notch filter, R-peak detection with NeuroKit2, and removal of implausible RR intervals. If less than 80 % of the RR intervals are plausible, no heart-rate features are reported for that recording.
- **GSR:** conversion to skin conductance (µS), 3 Hz low-pass filter, and a split into tonic level and phasic responses. If a recording is outside the range of the conversion formula, inverted ADC counts are used instead. The `gsr_unit` column shows which.
- **Features:** heart rate, SDNN, RMSSD, skin conductance level and responses for each 2-minute block, also relative to the participant's first rest.

Results go to `data/processed/`: `features_all.csv`, `quality_report.csv`, `performance_all.csv`, and one folder per recording with the cleaned signals, RR intervals, features and a quality figure. A repeat run refreshes these outputs. Add `--only P02` to either script to process only recordings whose name starts with `P02`.

The game labels describe the activities. They are not a measurement of stress.

## Course hand-in

The repository contains source code. Participant recordings, questionnaires, executed notebooks and generated results are kept in a private course storage. The report and presentation are separate course deliverables.
