import { randomUUID } from "node:crypto";
import { describe, expect, it } from "vitest";
import { actor, request, type Actor } from "../harness/harness.js";

/**
 * The chunked song upload through the API: multipart parsing, chunks written
 * to disk and reassembled, format checks and the song row.
 *
 * Copied from deejaytools-api and adapted for HTTP only. The build after the
 * upload, and its cleanup when the Drive upload fails, run in
 * deejaytools-worker-cog (ADR-0020), which this suite does not run; the
 * service's own pytest suite covers them through the worker routes.
 */

/** A small file that passes the MP3 check: an empty ID3v2.4 header, then a
 * recognisable payload standing in for the audio frames. */
const AUDIO_PAYLOAD = Buffer.from(`audio-frames-${"x".repeat(3000)}-end`);
const MP3 = Buffer.concat([Buffer.from([0x49, 0x44, 0x33, 0x04, 0, 0, 0, 0, 0, 0]), AUDIO_PAYLOAD]);

function sendChunk(
  user: Actor,
  opts: { uploadId: string; index: number; total: number; bytes: Buffer; extra?: Record<string, string> }
) {
  const form = new FormData();
  form.set("upload_id", opts.uploadId);
  form.set("chunk_index", String(opts.index));
  form.set("total_chunks", String(opts.total));
  form.set("original_filename", "my routine.mp3");
  form.set("mime_type", "audio/mpeg");
  form.set("division", "Classic");
  for (const [k, v] of Object.entries(opts.extra ?? {})) form.set(k, v);
  form.set("chunk", new File([new Uint8Array(opts.bytes)], "chunk"));
  return request("POST", "/v1/songs/upload/chunk", { token: user.token, form });
}

/** A new partner of the actor's: every song is for a partner. */
async function partnerOf(who: Actor): Promise<Record<string, string>> {
  const partner = await who.post("/v1/partners", { first_name: "Pat", last_name: "P", partner_role: "follower" });
  return { partner_id: partner.body.data.id as string };
}

describe("song upload (integration)", () => {
  it("refuses an upload with a missing chunk, a non-audio file, or a malformed upload id", async () => {
    const alice = await actor("alice");
    const extra = await partnerOf(alice);

    const gappy = randomUUID();
    await sendChunk(alice, { uploadId: gappy, index: 0, total: 3, bytes: MP3.subarray(0, 100) });
    const missing = await sendChunk(alice, { uploadId: gappy, index: 2, total: 3, bytes: MP3.subarray(200), extra });
    expect(missing.status).toBe(409);
    expect(missing.body.error.code).toBe("CHUNK_MISSING");

    const notAudio = await sendChunk(alice, {
      uploadId: randomUUID(),
      index: 0,
      total: 1,
      bytes: Buffer.from("this is a text file, not a song"),
      extra,
    });
    expect(notAudio.status).toBe(400);
    expect(notAudio.body.error.code).toBe("UNSUPPORTED_FORMAT");

    const bad = await sendChunk(alice, { uploadId: "not-a-uuid", index: 0, total: 1, bytes: MP3 });
    expect(bad.status).toBe(400);
  });

  it("an upload with neither a partner nor a managed partnership is refused", async () => {
    const alice = await actor("alice");
    const res = await sendChunk(alice, { uploadId: randomUUID(), index: 0, total: 1, bytes: MP3 });
    expect(res.status).toBe(400);
    expect(res.body.error.message).toBe("A song needs a partner or a managed partnership");
    expect((await alice.get("/v1/songs")).body.data).toEqual([]);
  });

  it("a partner that isn't yours is refused", async () => {
    const alice = await actor("alice");
    const bob = await actor("bob");
    const bobsPartner = await bob.post("/v1/partners", { first_name: "B", last_name: "P", partner_role: "follower" });
    const res = await sendChunk(alice, {
      uploadId: randomUUID(),
      index: 0,
      total: 1,
      bytes: MP3,
      extra: { partner_id: bobsPartner.body.data.id },
    });
    expect(res.status).toBe(400);
  });
});
