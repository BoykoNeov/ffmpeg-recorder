# FFmpeg Recorder

A small Windows app that records a sound device **straight to MP3, Opus, FLAC or WAV**, with no
temporary project and no export step. It can also convert existing audio and video files.
It is a simple window on top of [ffmpeg](https://ffmpeg.org/).

![The FFmpeg Recorder window](docs/screenshot.png)

## Install

You need Windows 10 or 11.

1. **Install ffmpeg.** In a terminal, run:
   ```
   winget install Gyan.FFmpeg
   ```
2. **Install Python 3.8 or newer** if you don't have it, from
   [python.org](https://www.python.org/downloads/windows/). Tick **Add python.exe to PATH** in
   the installer. No extra Python packages are needed.
3. **Download the app**: get the zip from the
   [latest release](https://github.com/BoykoNeov/ffmpeg-recorder/releases/latest) and extract it
   anywhere.
4. Double-click **`Start recorder.bat`**.

Windows may warn you about a script downloaded from the internet. The app is one readable Python
file, `recorder.pyw`, so you can check it before running it.

## Record

1. Under **Source**, choose **Sound device** and pick a device. Press **Refresh** if you have just
   plugged it in.
2. Choose the **output file**, or keep the suggested name with the date and time.
3. Choose the **format** and **quality**.
4. Press **Record**, and **Stop** when you are done.

While it records you can see the sound level, elapsed time, file size and roughly how much longer
you can record. It warns you if no sound arrives for 10 seconds.

- **Stop after** ends the recording automatically: `90` means 90 minutes, `1:30` means 1 hour
  30 minutes, and `0:00:30` means 30 seconds.
- **Keep PC awake** prevents automatic sleep while recording. It cannot prevent sleep when you
  close the lid or choose Sleep yourself.

### Recording what you hear (computer sound)

Speakers are not in the list, because ffmpeg's DirectShow input only sees recording devices. To
record sound playing on the PC:

1. Install the free [VB-CABLE](https://vb-audio.com/Cable/) virtual device.
2. In Windows sound settings, set the output to **CABLE Input**.
3. In the app, record **CABLE Output**.

To hear the sound at the same time, open the **CABLE Output** properties in the classic Sound
control panel, and turn on **Listen to this device** on the **Listen** tab.

## Convert a file

Choose **File (convert)**, pick an audio or video file, choose the output and quality, and press
**Convert**. For video files, only the sound is kept.

## Which format?

| Format | Good for | Approximate size per hour |
|---|---|---|
| MP3 192 kbps | Playing anywhere | 86 MB |
| Opus 96 kbps | Small files with good quality | 43 MB |
| FLAC 16-bit | Lossless, long recordings | Depends on the sound |
| WAV 16-bit stereo, 44.1 kHz | Editing | 635 MB |

## Good to know

- Audio is written to disk continuously, so if the app crashes you should keep nearly all of an
  MP3 recording.
- Opus always uses 48 kHz.
- WAV files over 4 GB are saved as RF64, which some older players cannot open. Use FLAC for very
  long lossless recordings.
- Settings are kept in `%APPDATA%\FFmpegRecorder\settings.json`. To uninstall, delete that folder
  and the app folder.
- Make sure you are allowed to record: many places require consent to record people.

## License

[MIT](LICENSE). ffmpeg is a separate program with its own license and is not included.
