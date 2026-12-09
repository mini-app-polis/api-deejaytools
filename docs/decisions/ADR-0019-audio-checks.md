# ADR-0019: Songs are checked against a music standard, which flags and never rejects

**Date:** 2026-12-09
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

Competition music arrives in every format and at every loudness. From the
2027 season, events publish a music standard: the sample rate, bit depth or
bitrate, loudness and peak level a song should meet, so songs sound alike
on the competition sound system and a DJ does not ride the fader for each
one. Dancers produce their music months ahead, so they need to know whether
a file meets the standard before they upload it, and owners and admins need
to see which uploaded songs do not.

The standard will change. Thresholds are agreed with the people who run the
music, and a new season can move one without the songs already uploaded
being analysed again.

## Decision

### A check flags and never rejects

An audio check says, rule by rule, whether a file meets the standard. It
never refuses an upload, a submission or a check-in. A song that misses a
rule is still a song; the result is information for its owner and for
admins.

### The standard is a versioned file

Every threshold and severity is in `src/api_deejaytools/audio_standard.json`,
with a version. The code compares measurements with the file and holds no
threshold of its own. Changing the standard is a change to the file and its
version, reviewed like any other change.

### Measurements are kept apart from the result

What was measured of a file (codec, sample rate, bit depth, bitrate,
loudness, true peak, short-term loudness) is stored as it was measured.
Whether it passes is worked out from those measurements and the current
standard when it is read, by a pure function with no FFmpeg and no I/O, and
each result names the standard version it was judged against. A new
version of the standard re-judges every stored song at once without
analysing a file again.

### Owners and admins see the results

A song's audio check is shown to the song's owner and to admins. Event
staff do not see it: the check is advice to the dancer, not a judgement the
event acts on.

### Any signed-in user can check a file before uploading

A signed-in user can check a file without uploading it as a song. The file
is measured, judged and deleted; nothing is kept and nothing goes to Drive.
Checks are rate limited per user.

### FFmpeg measures

`ffprobe` reads the format and `ffmpeg`'s `ebur128` filter measures
loudness and true peak (ITU-R BS.1770, EBU Tech 3342). The API's image
installs FFmpeg (docs/OPERATIONS.md, "FFmpeg"). Measuring runs in a worker
thread on a temporary file, never in the request path of a song upload.

## Consequences

- A song that misses the standard is still accepted everywhere; nothing
  downstream may treat a flag as a refusal.
- Raising or lowering a threshold is a change to the standard file and its
  version, and every stored song is judged again by the new version the
  next time it is read.
- Songs uploaded before measuring existed are measured in the background,
  so results appear for them over time rather than at once.
- The API image is larger by FFmpeg and its libraries.

See [docs/AUDIO-CHECKS.md](../AUDIO-CHECKS.md) for each rule and how it is
measured.
