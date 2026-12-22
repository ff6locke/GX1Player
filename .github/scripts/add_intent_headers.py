#!/usr/bin/env python3
"""Add CinePlanet caller-header support to GX1 Media3 playback.

CinePlanetEX (and MX Player-style callers) open GX1 with ACTION_VIEW and pass
HTTP headers as the "headers" extra: a String[] of alternating key/value pairs,
e.g. ["Referer", "https://pan.quark.cn/", "User-Agent", "...", "Cookie", "..."].

This patch makes MainActivity:
  * read those headers from the launching intent (onCreate, and onNewIntent if
    the activity has one), also accepting ArrayList<String>, Bundle or JSON;
  * give every Media3 ExoPlayer it builds a media source factory whose HTTP
    requests carry the headers, but only while the caller's URI is the video
    being played (local files and later library picks are untouched).

Run from the project directory (the workflow's working-directory), or pass the
project directory as the first argument. Safe to run twice.
"""
from pathlib import Path
import re
import sys

MARKER = "GX1_INTENT_HEADERS"

project = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
path = project / "app/src/main/java/com/example/gx1player/MainActivity.kt"
if not path.is_file():
    raise SystemExit(f"MainActivity.kt not found at {path}")

s = path.read_text()
if MARKER in s:
    print("Caller-header support is already present; nothing to do.")
    sys.exit(0)

# ---------------------------------------------------------------------------
# 1. Helpers and state, inserted at the top of the MainActivity class body.
# ---------------------------------------------------------------------------
class_match = re.search(r"class\s+MainActivity\s*:\s*AppCompatActivity\(\)\s*\{[^\n]*\n", s)
if not class_match:
    raise SystemExit("Could not find 'class MainActivity : AppCompatActivity() {'")

if not re.search(r"\bvar\s+mediaUri\s*:\s*(?:android\.net\.)?Uri\?", s):
    raise SystemExit("Could not find the 'mediaUri' property the header scope depends on")

helpers = '''
    // GX1_INTENT_HEADERS: HTTP headers supplied by the calling app (e.g. CinePlanetEX)
    // with ACTION_VIEW. They are sent only while the caller's URI is the media playing.
    @Volatile private var gx1IntentHeaders: Map<String, String> = emptyMap()
    @Volatile private var gx1IntentHeadersUri: String? = null

    private fun gx1CaptureIntentHeaders(source: android.content.Intent?) {
        if (source == null) return
        val data = source.data ?: return
        val parsed = try {
            gx1ParseIntentHeaders(source)
        } catch (t: Throwable) {
            android.util.Log.w("GX1Headers", "Could not read caller headers", t)
            emptyMap()
        }
        gx1IntentHeaders = parsed
        gx1IntentHeadersUri = if (parsed.isEmpty()) null else data.toString()
        if (parsed.isNotEmpty()) {
            android.util.Log.i(
                "GX1Headers",
                "Caller supplied ${parsed.size} HTTP header(s): ${parsed.keys.joinToString()}"
            )
        }
    }

    private fun gx1ParseIntentHeaders(source: android.content.Intent): Map<String, String> {
        val out = LinkedHashMap<String, String>()
        fun put(key: String?, value: String?) {
            val k = key?.trim().orEmpty()
            val v = value?.trim().orEmpty()
            if (k.isEmpty() || v.isEmpty()) return
            if (k.any { it == '\\r' || it == '\\n' || it == ':' } || v.any { it == '\\r' || it == '\\n' }) return
            out[k] = v
        }
        if (source.extras?.containsKey("headers") != true) return out

        // MX Player / CinePlanetEX convention: String[] or ArrayList<String> of key, value, key, value...
        val pairs: List<String?>? = source.getStringArrayExtra("headers")?.toList()
            ?: source.getStringArrayListExtra("headers")
        if (pairs != null) {
            var i = 0
            while (i + 1 < pairs.size) {
                put(pairs[i], pairs[i + 1])
                i += 2
            }
            return out
        }

        source.getBundleExtra("headers")?.let { bundle ->
            for (key in bundle.keySet()) put(key, bundle.getString(key))
            return out
        }

        val text = source.getStringExtra("headers")
        if (!text.isNullOrBlank()) {
            try {
                val json = org.json.JSONObject(text)
                val keys = json.keys()
                while (keys.hasNext()) {
                    val key = keys.next()
                    put(key, json.optString(key, ""))
                }
            } catch (_: org.json.JSONException) {
                // Plain "Name: value" lines.
                text.lines().forEach { line ->
                    val colon = line.indexOf(':')
                    if (colon > 0) put(line.substring(0, colon), line.substring(colon + 1))
                }
            }
        }
        return out
    }

    // Same behaviour as ExoPlayer.Builder's default media source factory, except that
    // HTTP(S) requests carry the caller's headers while the caller's URI is playing.
    @androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
    private fun gx1HeaderMediaSourceFactory(): androidx.media3.exoplayer.source.MediaSource.Factory {
        val http = androidx.media3.datasource.DefaultHttpDataSource.Factory()
            .setAllowCrossProtocolRedirects(true)
        val headerAware = androidx.media3.datasource.ResolvingDataSource.Factory(http) { spec ->
            val headers = gx1IntentHeaders
            val owner = gx1IntentHeadersUri
            if (headers.isNotEmpty() && owner != null && owner == mediaUri?.toString()) {
                spec.withAdditionalHeaders(headers)
            } else {
                spec
            }
        }
        return androidx.media3.exoplayer.source.DefaultMediaSourceFactory(
            androidx.media3.datasource.DefaultDataSource.Factory(this, headerAware),
            androidx.media3.extractor.DefaultExtractorsFactory()
        )
    }

'''
s = s[: class_match.end()] + helpers + s[class_match.end():]

# Only search inside MainActivity from here on.
class_start = class_match.start()


def insert_after_line(text: str, index: int, statement: str) -> str:
    """Insert `statement` on a new line after the line containing `index`, same indent."""
    line_start = text.rfind("\n", 0, index) + 1
    line_end = text.find("\n", index)
    if line_end < 0:
        line_end = len(text)
    indent = re.match(r"[ \t]*", text[line_start:]).group(0)
    return text[:line_end] + "\n" + indent + statement + text[line_end:]


# ---------------------------------------------------------------------------
# 2. Capture headers from the launching intent, before playback starts.
# ---------------------------------------------------------------------------
on_create = s.find("super.onCreate(savedInstanceState)", class_start)
if on_create < 0:
    raise SystemExit("Could not find super.onCreate(savedInstanceState) in MainActivity")
s = insert_after_line(s, on_create, "gx1CaptureIntentHeaders(intent)")

new_intent = re.search(
    r"override\s+fun\s+onNewIntent\(\s*(\w+)\s*:\s*(?:android\.content\.)?Intent\??\s*\)\s*\{",
    s[class_start:],
)
if new_intent:
    param = new_intent.group(1)
    body_open = class_start + new_intent.end()  # just after '{'
    # Capture first, so a new stream never starts loading with the previous caller's headers.
    next_line = s.find("\n", body_open)
    following = s[next_line + 1:]
    indent = re.match(r"[ \t]*", following).group(0) or "        "
    s = s[: next_line + 1] + indent + f"gx1CaptureIntentHeaders({param})\n" + s[next_line + 1:]
    print(f"Hooked onNewIntent({param}).")
else:
    print("MainActivity has no onNewIntent; headers are read in onCreate only.")

# ---------------------------------------------------------------------------
# 3. Give every Media3 player builder the header-aware media source factory.
# ---------------------------------------------------------------------------
builder_re = re.compile(r"ExoPlayer\.Builder\(\s*this\s*,\s*[A-Za-z_][\w.]*\s*\)")
builders = list(builder_re.finditer(s, class_start))
if not builders:
    raise SystemExit("Could not find an 'ExoPlayer.Builder(this, <renderers>)' call in MainActivity")

for m in reversed(builders):
    chain_end = s.find(".build()", m.end())
    chain = s[m.end(): chain_end if chain_end >= 0 else m.end()]
    if "setMediaSourceFactory" in chain:
        raise SystemExit(
            "An ExoPlayer builder already sets its own media source factory; "
            "merge the header data source into it instead of overriding it"
        )
    s = s[: m.end()] + "\n            .setMediaSourceFactory(gx1HeaderMediaSourceFactory())" + s[m.end():]

path.write_text(s)
print(
    f"Media3 playback now sends caller-supplied HTTP headers ({len(builders)} player builder(s) patched)."
)
