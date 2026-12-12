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

The owner and admins can also check an uploaded song again (amended
December 2026). A re-check counts against the caller's daily checks, and a
song waits a configured number of hours after its last check, admins too,
so SH Labs is not asked about the same file over and over.

### Any signed-in user can check a file before uploading

A signed-in user can check a file without uploading it as a song. The file
is measured, judged and deleted; nothing is kept and nothing goes to Drive.
Checks are rate limited per user.

### AI detection is information, from SH Labs

Each file is also sent to SH Labs' AI music detection when it is measured.
Its result (prediction, probability, confidence and the rest of its
response) is stored as SH Labs returns it and passed to the user as SH Labs
reports it. It is not a rule of the standard: there is no threshold, flag
or requirement of ours, and a result never affects a song anywhere.

- **The file reaches SH Labs by a signed link.** SH Labs fetches audio from
  a URL and takes no upload. The API serves the one file at a short-lived
  signed URL that expires within minutes, and passes that URL to SH Labs.
  Drive sharing is never changed.
- **Opting out is per upload, chosen at upload time.** Each song upload
  carries its own choice, which cannot be changed later. An opted-out file
  is never sent, and its AI result is recorded as not checked (opted out).
  The upload form says in a line that the file is sent to SH Labs for an
  informational AI check unless the user opts out, and the Privacy page
  names SH Labs.
- **The Check a song page has no opt-out** (amended 2026-12-09). Sending
  the song to SH Labs is the page's purpose, so it says so instead. It
  also takes a song as a link (a Spotify track, an ISRC or a direct audio
  URL), which SH Labs checks as it takes it; the API never fetches it.
  Every check made there is kept as history (`audio_checks`), never listed
  back to the user.
- **An SH Labs failure fails only the AI result.** It is stored as the AI
  result's error; the file's other measurements are kept as usual.
- The key is `SHLABS_API_KEY`, in the service's Doppler config for each
  environment.

### FFmpeg measures

`ffprobe` reads the format and `ffmpeg`'s `ebur128` filter measures
loudness and true peak (ITU-R BS.1770, EBU Tech 3342). The API's image
installs FFmpeg (docs/OPERATIONS.md, "FFmpeg"). Measuring runs in a worker
thread on a temporary file, never in the request path of a song upload.

### Waveforms come from the same pass (amended December 2026)

My Content draws each song's waveform from peaks computed when the song is
measured, by a second output of the same `ffmpeg` decode, and stored with
its check. The web app never downloads or decodes audio for it. The peaks
are shown to the same people as the check, its owner and admins. Their
count is a setting (`DEEJAYTOOLS_WAVEFORM_PEAKS`). Songs measured before
are filled in by a scheduler backfill that runs only the waveform's decode:
it is not a check, never calls SH Labs and never counts against anyone's
checks.
Each stretch also keeps its RMS level beside its peak, from the same PCM
(linear, as a fraction of full scale), so a mastered song draws as a body
under its peaks rather than a solid wall; songs with peaks and no RMS are
redone by the same backfill.

### A song is checked as soon as it is built (amended December 2026)

An uploaded song is checked right after its background build records it,
in the same job, from the bytes the build has just uploaded, instead of
waiting for the scheduler, which checks one song a tick. The scheduler
still checks the backlog, and any song whose check after its build failed.
It is the same check as the scheduler's: the upload's AI detection choice,
and no count against anyone's daily checks. The two never check a song
twice: each takes the song's advisory lock and looks again whether the song
is due once it holds it. A check never fails a build.

## Consequences

- A song that misses the standard is still accepted everywhere; nothing
  downstream may treat a flag as a refusal.
- Raising or lowering a threshold is a change to the standard file and its
  version, and every stored song is judged again by the new version the
  next time it is read.
- Songs uploaded before measuring existed are measured in the background,
  so results appear for them over time rather than at once. A new upload's
  result appears moments after its build.
- The API image is larger by FFmpeg and its libraries.
- Every file not opted out is sent to a third party, SH Labs, whose
  retention of submitted audio its documentation does not state. Users are
  told on the upload form and the Privacy page, and can opt out per upload.
- SH Labs' free plan limits requests per minute, day and month, so AI
  results can lag behind the other measurements when many songs arrive.

See [docs/AUDIO-CHECKS.md](../AUDIO-CHECKS.md) for each rule and how it is
measured.
