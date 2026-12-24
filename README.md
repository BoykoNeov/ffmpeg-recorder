# FFmpeg Recorder

A small Windows app that records **what your computer plays, a microphone, or both**, straight to
MP3, Opus, FLAC or WAV. There is no temporary project and no export step. It also converts and
trims files. It is a simple window on top of [ffmpeg](https://ffmpeg.org/).

![The FFmpeg Recorder window](docs/screenshot.png)

## Install

You need Windows 10 or 11.

1. Download **`FFmpegRecorder.exe`** from the
   [latest release](https://github.com/BoykoNeov/ffmpeg-recorder/releases/latest) and put it
   anywhere you like.
2. Open it. If ffmpeg is missing, press **Install it** at the top of the window and then
   **Check again**. You can also install it yourself with `winget install Gyan.FFmpeg`, or put
   `ffmpeg.exe` next to the app.

The exe is not signed, so Windows SmartScreen may warn you: choose **More info > Run anyway**.
It is built by [GitHub Actions](https://github.com/BoykoNeov/ffmpeg-recorder/actions) from the
code in this repository.

### Or run it with Python

Download the source zip from the release, extract it, and double-click `Start recorder.bat`. It
needs [Python 3.8 or newer](https://www.python.org/downloads/windows/) with **Add python.exe to
PATH** ticked, and no extra packages.

## Record

1. Under **Record**, choose a source:
   - **Computer sound: ...** records what those speakers or headphones play. Choose the ones you
     are listening to.
   - **Input: ...** records a microphone or line input.
2. To record a call or interview, add the other source under **Mixed with**.
3. Press **Check level** to see that sound is arriving. Nothing is saved while checking.
4. Choose the output file and quality, then press **Record**.

### Quality

| Format | Good for | Approximate size per hour |
|---|---|---|
| MP3 192 kbps | Playing anywhere | 86 MB |
| Opus 96 kbps | Small files with good quality | 43 MB |
| FLAC 16-bit | Lossless, long recordings | Depends on the sound |
| WAV 16-bit stereo, 48 kHz | Editing | 690 MB |

- **Volume boost** makes everything louder; a limiter prevents distortion.
- **Even out volume** raises quiet parts, which helps with speech. It also raises background noise.
- **Reduce noise** lowers steady hiss.

### Timing

- **Start at** starts at the next time it is, for example, `20:00`. Leave the app open.
- **Stop after** counts recorded sound: `90` is 90 minutes, `1:30` is 1 hour 30 minutes and
  `0:00:30` is 30 seconds. Pauses and skipped silence do not count.
- **New file every** splits long recordings into numbered files, with no sound lost in between.
- **Wait for sound** begins when something is heard. **Skip silence** leaves out silences longer
  than 2 seconds. If quiet sound is skipped, choose a lower level such as -60 dB.

### Options

- **Keep PC awake** prevents automatic sleep while recording or waiting. It cannot prevent sleep
  when you close the lid or choose Sleep yourself.
- **Minimize to tray** hides the window when minimized. The tray icon is red while recording;
  right-click it to record, pause or stop.
- **Hotkeys** work from any program: Ctrl+Alt+R records and stops, Ctrl+Alt+P pauses.

## Convert files

Add any number of audio or video files, choose a format and press **Convert all**. Existing files
are never replaced.

## Trim

Choose a file, drag across the picture to mark the part to keep, and press **Save trimmed copy**.
The original is not changed, and there is no loss of quality.

## Good to know

- Sound is written to disk continuously. If the app crashes, ffmpeg still completes the file.
- With many sound cards, the Windows volume of the speakers also changes how loud **Computer
  sound** is recorded. Keep it at 50% or more, or use **Volume boost**. Turn down the headphones or
  the speakers themselves if it is too loud.
- Protected streams may record as silence.
- Opus always uses 48 kHz. WAV files over 4 GB are saved as RF64, which some older players cannot
  open.
- Make sure you are allowed to record: many places require consent to record people.
- Problems? Run `FFmpegRecorder.exe --self-test C:\some\folder`. It records 3 seconds from every
  device and writes a `report.txt`. Listen to the recordings before sharing them.
- Settings are in `%APPDATA%\FFmpegRecorder\settings.json`. To uninstall, delete that folder and
  the app.

## Development

`python tests/test_core.py` runs the tests with made-up sound. The code is plain Python with no
dependencies: `ffrec/audio.py` captures sound, `engine.py` mixes and splits it, `ffmpeg.py` runs
ffmpeg, `winshell.py` handles the tray and hotkeys, and `app.py` is the window.

## License

[MIT](LICENSE). ffmpeg is a separate program with its own license and is not included.
