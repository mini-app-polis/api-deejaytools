# Audio checks

An audio check compares a song file with the competition music standard and
says, rule by rule, whether the file meets it. A check flags and never
rejects (ADR-0019).

The standard's values (every target, limit and tolerance) are in
[`src/api_deejaytools/audio_standard.json`](../src/api_deejaytools/audio_standard.json),
with its version. This page explains the rules and how each is measured; it
does not repeat the values, so the file is the one place to read or change
them.

## Formats

The standard names the formats it knows, each by its ffprobe codec and
container names and the extensions it is saved with, and says whether each
is **lossless** (WAV, AIFF, FLAC) or **lossy** (MP3, AAC). Some rules apply
to every file, some only to lossless or only to lossy files.

WAV and AIFF share their codecs (PCM), so the container tells them apart.

## Rules

Each rule's result is **pass**, **flag** or **unmeasured**. Unmeasured means
the value could not be read from the file; the file is neither passed nor
flagged on that rule.

| Rule | Applies to | What is compared |
|---|---|---|
| File format | every file | The codec and container are one of the standard's formats. A file in any other format is flagged here and judged only on the rules for every file. |
| File extension | every file | The extension is one the detected format uses, so an MP3 saved as `.wav` is flagged. Compared without case or the dot. |
| Sample rate | lossless and lossy, each with its own rule | The sample rate equals the standard's. |
| Bit depth | lossless | The bit depth equals the standard's. |
| Bitrate | lossy | The bitrate is at least the standard's. |
| Integrated loudness | every file | The whole song's loudness is within the tolerance of the target, both bounds included. |
| True peak | every file | The highest true peak is at or below the limit. |
| Maximum short-term loudness | every file | The loudest three-second stretch is at or below the limit. |

Not checked: mono or stereo, and loudness range. The standard recommends a
lossless file at its sample rate and bit depth, and leaves loudness range
unrestricted.

## AI detection

AI detection is not a rule and has no row above. When a file is measured it
is also sent to SH Labs' AI music detection, unless it was uploaded with the
opt-out, and SH Labs' response is stored and shown as SH Labs reports it:
information, never a flag (ADR-0019). An opted-out file's AI result is "not
checked (opted out)"; an SH Labs error is stored as the AI result's error and
does not affect the other measurements.

## How each value is measured

- **Codec, container, sample rate, bit depth, bitrate**: `ffprobe`'s format
  and first audio stream. Bit depth is read for lossless files only.
- **Integrated loudness, true peak, maximum short-term loudness**: one pass
  of `ffmpeg`'s `ebur128` filter with `peak=true`, per ITU-R BS.1770 and EBU
  Tech 3342. Integrated loudness is in LUFS, true peak in dBTP, short-term
  loudness in LUFS over three-second windows.

## Waveforms

Each uploaded song's waveform is drawn on My Content from peaks stored with
its check, so the web app never downloads or decodes audio to draw it. The
peaks come from the same `ffmpeg` pass as the loudness: FFmpeg decodes the
file once and feeds both the `ebur128` filter and a second output that
writes the audio as 8 kHz mono PCM, which is reduced to
`DEEJAYTOOLS_WAVEFORM_PEAKS` numbers (docs/OPERATIONS.md): each the loudest
sample of one equal stretch of the song, from 0 to 1 of full scale, in play
order. Beside them, the same stretches' RMS levels: as many numbers, each
the square root of the stretch's mean square sample, from 0 to 1 of full
scale, linear (not in dB). A mastered song's peaks alone draw as a solid
wall; the RMS is the body under them, so the web app draws both layers at
its own bar count. Neither is normalised, so a quiet song draws quiet. They
are stored in `song_audio_checks.waveform_peaks` and `waveform_rms` and
served as the song's `audio_check.waveform_peaks` and
`audio_check.waveform_rms` (docs/API.md), to the same people as the rest of
the check: its owner and admins. A song with none reads null: the web app
shows no waveform for it, not an error. A Check a song answer has none.

A re-check measures the song again and replaces its waveform with the rest.
A waveform that cannot be read never makes the check an error; the
measurements stand without it.

Songs measured before waveforms were kept, or before their RMS was, get
both from the scheduler's waveform backfill
(`song_waveforms.backfill_waveforms`), one song a tick after the audio
check: it downloads the stored file and runs only the waveform's decode,
replacing any peaks the song had with peaks at the current count. It is not a check: it never calls SH Labs, never changes
the measurements, the AI result or `checked_at` (so `recheck_after` stays),
and never counts against anyone's checks. A song whose check failed is left
to that check's own retry. A file whose waveform cannot be read is tried
again a day later, keeping any peaks it had; so does a song whose waveform
was last tried within the day. A new `DEEJAYTOOLS_WAVEFORM_PEAKS` applies to songs
measured after it; stored waveforms keep their count.

## Measurements and results

Measurements are stored as measured. A result is worked out from them and
the current standard when it is read (`audio_standard.evaluate`, a pure
function), and carries the version of the standard it was judged against.
Changing the standard re-judges every stored song without measuring a file
again.

## When songs are checked

An uploaded song is checked as soon as its build records it
(`audio_checks.check_song_if_due`, docs/DRIVE.md "Background build"), in
the same background job, so its result is there moments after the upload
rather than at the scheduler's turn. Every upload goes through that build:
a user's own, a team or managed partnership song, and one uploaded for its
owner. The build measures the bytes it has just uploaded to Drive, so the
file is not downloaded again; a build that reused a file already in Drive
(after a restart) downloads it.

The scheduler checks one song a tick (`audio_checks.check_songs`): songs
never checked come first, newest upload first, then the backlog of older
songs. It downloads the file from Drive to a temporary file, measures it,
and stores the measurements in `song_audio_checks` (docs/SCHEMA.md). A file
that cannot be downloaded or measured is stored with its error, and checked
again a day later; so is one whose AI result failed or was not configured.

Both are the same check: the same AI detection choice, the same retries,
and neither counts against anyone's daily checks or holds the song for a
re-check (only `recheck_after` follows, from `checked_at`). A song is
checked once even when the build and the scheduler reach it together: each
takes the song's check lock (a Postgres advisory lock, shared by every
replica) and looks again whether the song is still due once it holds it,
so the other finds it held, or already checked, and leaves it. A check
after a build that fails, for any reason, never fails the build: it is
logged (`audio_check_after_build_failed`), reported as the scheduler's step
is (docs/OPERATIONS.md), and the song is left unchecked for the scheduler.

The AI detection choice is made per upload (`ai_detection_opt_out` on
`POST /v1/songs/upload/chunk`), and again on a re-check, which replaces it.
A song uploaded before the choice was offered is not sent until it is
re-checked; its AI result is "not asked".

## Handed to deejaytools-worker-cog

The scheduler's three song steps, its song lengths (docs/DRIVE.md "Song
lengths"), its audio check and its waveform backfill, move to
deejaytools-worker-cog ([ADR-0020](decisions/ADR-0020-deejaytools-worker-hand-off.md)),
each on its own switch (`WORKER_SONG_LENGTHS`, `WORKER_AUDIO_CHECKS`,
`WORKER_WAVEFORMS`, docs/OPERATIONS.md), off unless set. Off, the tick runs
the step as above. On, the tick does not run it: when a song is due it sends
the worker one message (`deejaytools.song-length`, `deejaytools.audio-check`
or `deejaytools.waveform`, naming the song), and the worker claims the song
through `/v1/worker/...` (docs/API.md).

Each step is split in two. The worker computes: it downloads the stored file
and reads its length from the headers, or measures it with the same ffprobe
and ebur128 passes, or draws its waveform with the same decode. The API
records, with the step's own code: the claim picks the song the tick would
pick and hands over what the computation needs (the Drive file, the
extension the song's names give, the waveform's number of points; the
standard is not among them, since a check is judged when it is read), and
the completion is stored as the tick stores its own. For an audio check the
API adds SH Labs' AI detection and stores the check under the song's check
lock, only while the song is still due, so a song its build or a recheck
checked meanwhile keeps that check. A failure the worker reports is stored
as the tick stores a file it cannot download: tried again a day later.

The steps have no job rows, so a claimed song is leased to its claim in
`worker_leases` (`services/song_leases.py`), one row per step and song,
for `song_leases.LEASE_MS`: a leased song is not handed out again, and one
whose lease ran out is claimed afresh. Completing or failing deletes the
lease; leases of claims that never came back are cleared a day after they
ran out.

A song's build still checks it right after recording it, and a recheck
still runs here: only the scheduler's step moves. A build the worker ran
(`WORKER_SONG_BUILDS`, docs/DRIVE.md "Background build") is not checked
right after: the scheduler's step (or the worker's, with
`WORKER_AUDIO_CHECKS` on) checks it on its next tick.

## Checking a song before uploading it

Signed-in users check a song on the web app's Check a song page,
`DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY` times a day (docs/OPERATIONS.md), files,
links and song re-checks together. A file (`POST /v1/audio-checks`) is
measured and judged like a stored song, sent to SH Labs, answered and
deleted. A link (`POST /v1/audio-checks/link`), for a song there is no file
for yet, is a Spotify track link, an ISRC or a direct audio URL: SH Labs
checks it as it takes it and the API never fetches it, so the answer has
the AI result and every standard rule unmeasured. The page has no AI
opt-out: sending the song to SH Labs is its purpose, and it says so.

Every check is kept in `audio_checks` (docs/SCHEMA.md) indefinitely, with
who checked, what (the file's name or the link), the measurements and the
AI result. Nothing lists them back to the user.

## Checking an uploaded song again

A song's owner, and an admin, can check an uploaded song again from its
audio check dialog (`POST /v1/audio-checks/songs/{id}`), whether it was
checked before or not, for instance to ask SH Labs again after a failed
answer or with a changed choice. The stored file is measured again and
never changed, the AI question is asked again and the answer replaces the
song's stored choice, and the new check replaces the song's check.

A re-check counts against the caller's day with the Check a song page's
checks. A song can be checked again `DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS`
after its last check, by the scheduler or by a re-check, admins included;
until then the dialog says when (`recheck_after` on song reads). A song is
checked once at a time. Both limits are served publicly
(`GET /v1/audio-checks/limits`), so the web app never writes a number of its
own.

## Publishing the standard

The standard is public as soon as it is defined: `GET /v1/audio-checks/standard`
serves the current file, and the web app's Music standard page is built from
it, with an explanation of each rule for dancers. A new version is published
by the same change that defines it; nothing holds it for a season.

## Changing the standard

1. Edit `src/api_deejaytools/audio_standard.json`: the value, and the
   `version`. Once deployed, the public standard and the Music standard page
   show it.
2. Run the unit tests. `tests/unit/test_audio_standard.py` reads every
   threshold from the file and tests each rule at, just inside and just
   outside it, so it needs no change for a new value.
3. A new kind of rule (a comparison the file cannot express) is a code
   change to `audio_standard.py` and its tests.
