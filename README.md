# MLBSA Stress ECG

Milestone 2 for the TU Berlin BioSens project. An ESP32-S3 records ECG from an AD8232 and skin response from a Grove GSR sensor during rest and three browser games. The board saves paired samples in flash during recording. After the run, download the board's binary recording and the browser's game event CSV.

## Repository layout

| File or folder | Purpose |
| --- | --- |
| `BioSens M2 Pilot/` | PlatformIO firmware, partition settings and build scripts |
| `BioSens task session/triple_games.html` | Browser interface embedded in the firmware at build time |
| `acquisition.py` | Imports the downloaded files, matches the session IDs, checks timing and exports the phase and timing tables |
| `preprocessing.py` | Runs acquisition, filters and plots ECG, detects candidate beats, screens signal quality and compares games with the preceding rest |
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
2. Use a fresh test code. Select **Two steps**, 10 seconds per arithmetic question and 3 seconds per Stroop word. For a common pilot setup choose arithmetic → Stroop → falling targets and **1 second per fall**. The page defaults to 1.8 seconds. Four sessions used 1 second and one used 1.8 seconds. Game order also varied.
3. Check the preview and complete the pre-session form. Look for **Start games and recording**. If the button says **Start session**, you are in standalone mode.
4. Click once. The board schedules the start 6 seconds ahead. Look for **ESP32 start confirmed** and a countdown. Keep the tab visible while Wi-Fi turns off. The countdown is outside the 12 minutes.
5. The first 2 minutes are rest. Each of the three games lasts 2 minutes and follows its own 2-minute rest. After the last game, finish the post-session form, save the CSV and reconnect to the board for the binary file.

## Run the analysis on the M2 pilot

Use Python 3.12. Run these commands from the repository root in PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

For a local rerun, place the course group's existing private `inputs/` folder next to the scripts. It contains the original pilot pairs such as `P01.bin` and `P01.csv`, plus `session_notes.csv` with the participant codes, file hashes and session notes. The scripts use the hashes to verify the original files. Keep this folder in the approved local environment and out of Git.

```powershell
.\.venv\Scripts\python.exe preprocessing.py
```

Run `acquisition.py` with the same Python executable if you only want the import and timing checks. Generated game copies go in `games/`. Timing tables, processed segments and figures go in `results/`. A repeat run refreshes these outputs. The original inputs are read only.

The screen checks ADC limit hits and agreement between two beat detectors. Heart-rate features are reported for candidate minutes that pass. The game labels describe the activities. GSR changes are reported in raw ADC counts, and survey ratings come from recorded answers.

## Course hand-in

The repository contains source code. Keep participant recordings, questionnaires, executed notebooks and generated results in private course storage. The report and presentation are separate course deliverables.
