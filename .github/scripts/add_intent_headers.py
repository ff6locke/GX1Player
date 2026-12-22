#!/usr/bin/env python3
"""Add CinePlanet caller-header support to GX1 Media3 and LibVLC playback.

CinePlanetEX (and MX Player-style callers) open GX1 with ACTION_VIEW and pass
HTTP headers as the "headers" extra: a String[] of alternating key/value pairs,
e.g. ["Referer", "https://pan.quark.cn/", "User-Agent", "...", "Cookie", "..."].

This patch:
  * adds playback/Gx1CallerHeaders.kt, which holds the caller's headers for the
    caller's URI only (local files and later library picks are untouched);
  * makes MainActivity read the headers from the launching intent (onCreate, and
    onNewIntent if present), also accepting ArrayList<String>, Bundle or JSON;
  * gives every Media3 ExoPlayer a media source factory that sends the headers;
  * makes Gx1LibVlcEngine send them too: User-Agent and Referer as LibVLC media
    options, and any other header (Cookie, Authorization, ...) through a
    loopback proxy, because LibVLC 3 has no per-media option for those.

Run from the project directory (the workflow's working-directory), or pass the
project directory as the first argument. Safe to run twice.
"""
from pathlib import Path
import re
import sys

MARKER = "GX1_INTENT_HEADERS"

project = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
src = project / "app/src/main/java/com/example/gx1player"
activity_path = src / "MainActivity.kt"
engine_path = src / "playback/Gx1LibVlcEngine.kt"
holder_path = src / "playback/Gx1CallerHeaders.kt"

for p in (activity_path, engine_path):
    if not p.is_file():
        raise SystemExit(f"Expected source file not found: {p}")


def insert_after_line(text: str, index: int, statement: str) -> str:
    """Insert `statement` on a new line after the line containing `index`, same indent."""
    line_start = text.rfind("\n", 0, index) + 1
    line_end = text.find("\n", index)
    if line_end < 0:
        line_end = len(text)
    indent = re.match(r"[ \t]*", text[line_start:]).group(0)
    return text[:line_end] + "\n" + indent + statement + text[line_end:]


def insert_before_line(text: str, index: int, statement: str) -> str:
    """Insert `statement` on a new line before the line containing `index`, same indent."""
    line_start = text.rfind("\n", 0, index) + 1
    indent = re.match(r"[ \t]*", text[line_start:]).group(0)
    return text[:line_start] + indent + statement + "\n" + text[line_start:]


# ---------------------------------------------------------------------------
# 1. Shared holder + loopback header proxy (new file).
# ---------------------------------------------------------------------------
HOLDER = r'''package com.example.gx1player.playback

import android.net.Uri
import android.util.Log
import java.io.BufferedInputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.URL
import java.util.concurrent.ConcurrentHashMap

/**
 * GX1_INTENT_HEADERS: HTTP headers handed over by the app that opened a video
 * (e.g. CinePlanetEX). They apply only to that exact URI.
 */
object Gx1CallerHeaders {
    private const val TAG = "GX1Headers"
    private val LIBVLC_OPTION_HEADERS = setOf("user-agent", "referer")

    @Volatile private var ownerUri: String? = null
    @Volatile private var headers: Map<String, String> = emptyMap()

    /** Replace the caller headers; an empty map clears them. */
    fun set(uri: String?, newHeaders: Map<String, String>) {
        if (uri == null || newHeaders.isEmpty()) {
            ownerUri = null
            headers = emptyMap()
        } else {
            headers = newHeaders
            ownerUri = uri
        }
    }

    /** The caller headers if [uri] is the URI they were supplied with, otherwise none. */
    fun headersFor(uri: String?): Map<String, String> {
        val owner = ownerUri ?: return emptyMap()
        return if (uri != null && uri == owner) headers else emptyMap()
    }

    // The caller URI LibVLC is currently streaming, so other players can stay off it.
    @Volatile private var libVlcActiveUri: String? = null

    fun libVlcOpened(uri: Uri) {
        libVlcActiveUri = uri.toString()
    }

    fun libVlcReleased() {
        libVlcActiveUri = null
    }

    /**
     * True while LibVLC is playing the caller's URI. Callers such as CinePlanetEX often
     * hand over their own single-consumer local server, so a second player (e.g. the
     * Media3 instance kept for the controller UI) must not open another stream to it.
     */
    fun isCallerUriBusyInLibVlc(uri: String?): Boolean {
        val owner = ownerUri ?: return false
        return uri != null && uri == owner && libVlcActiveUri == owner
    }

    /** A server on this device (the caller's own local proxy); it needs no proxy in front. */
    fun isLoopback(uri: Uri): Boolean {
        val host = uri.host?.lowercase()?.trim('[', ']') ?: return false
        return host == "127.0.0.1" || host == "localhost" || host == "::1"
    }

    /**
     * The URI LibVLC should open: the original one, or a loopback proxy URI when the
     * caller sent headers LibVLC cannot send itself (anything but User-Agent / Referer).
     */
    fun libVlcUri(uri: Uri): Uri {
        if (uri.scheme != "http" && uri.scheme != "https") return uri
        if (isLoopback(uri)) {
            if (headersFor(uri.toString()).isNotEmpty()) {
                Log.i(TAG, "Caller URI is on this device; LibVLC opens it directly without the header proxy")
            }
            return uri
        }
        val h = headersFor(uri.toString())
        if (h.keys.all { it.lowercase() in LIBVLC_OPTION_HEADERS }) return uri
        return try {
            val proxied = Uri.parse(Proxy.wrap(uri.toString(), h))
            Log.i(TAG, "LibVLC opens caller URI through header proxy (${h.keys.joinToString()})")
            proxied
        } catch (t: Throwable) {
            Log.w(TAG, "Header proxy unavailable; LibVLC opens without extra headers", t)
            uri
        }
    }

    /** Per-media options for the headers LibVLC 3 can send itself. */
    fun addLibVlcOptions(media: org.videolan.libvlc.Media, uri: Uri) {
        if (uri.scheme != "http" && uri.scheme != "https") return
        for ((key, value) in headersFor(uri.toString())) {
            when (key.lowercase()) {
                "user-agent" -> media.addOption(":http-user-agent=$value")
                "referer" -> media.addOption(":http-referrer=$value")
            }
        }
    }

    /** Minimal GET/HEAD relay on 127.0.0.1 that adds the caller headers and keeps Range seeking. */
    private object Proxy {
        private const val PREFIX = "/gx1h/"
        private const val MAX_REDIRECTS = 8

        private class Route(val origin: String, val headers: Map<String, String>)

        private val routes = ConcurrentHashMap<String, Route>()
        private var server: ServerSocket? = null

        @Synchronized
        fun wrap(target: String, headers: Map<String, String>): String {
            val url = URL(target)
            val origin = url.protocol + "://" + url.authority
            val token = "%08x".format((origin + "\n" + headers.toString()).hashCode())
            routes[token] = Route(origin, headers)
            val port = ensureServer()
            var file = url.file
            if (!file.startsWith("/")) file = "/$file"
            // Relative playlist/segment URLs resolve under the same token, so HLS keeps its headers.
            return "http://127.0.0.1:$port$PREFIX$token$file"
        }

        private fun ensureServer(): Int {
            val existing = server
            if (existing != null && !existing.isClosed) return existing.localPort
            val socket = ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"))
            server = socket
            Thread({
                while (!socket.isClosed) {
                    val client = try {
                        socket.accept()
                    } catch (_: Exception) {
                        break
                    }
                    Thread({ serve(client) }, "gx1-header-proxy-conn").apply {
                        isDaemon = true
                        start()
                    }
                }
            }, "gx1-header-proxy").apply {
                isDaemon = true
                start()
            }
            Log.i(TAG, "Header proxy listening on 127.0.0.1:${socket.localPort}")
            return socket.localPort
        }

        private fun serve(client: Socket) {
            client.use { socket ->
                try {
                    socket.soTimeout = 30_000
                    val input = BufferedInputStream(socket.getInputStream())
                    val out = socket.getOutputStream()
                    val requestLine = readHttpLine(input) ?: return
                    val requestHeaders = HashMap<String, String>()
                    while (true) {
                        val line = readHttpLine(input) ?: break
                        if (line.isEmpty()) break
                        val colon = line.indexOf(':')
                        if (colon > 0) {
                            requestHeaders[line.substring(0, colon).trim().lowercase()] =
                                line.substring(colon + 1).trim()
                        }
                    }
                    val parts = requestLine.split(' ')
                    val method = parts.getOrNull(0)?.uppercase() ?: return
                    val path = parts.getOrNull(1) ?: return
                    if (method != "GET" && method != "HEAD") {
                        writeEmpty(out, 405, "Method Not Allowed")
                        return
                    }
                    if (!path.startsWith(PREFIX)) {
                        writeEmpty(out, 404, "Not Found")
                        return
                    }
                    val rest = path.substring(PREFIX.length)
                    val slash = rest.indexOf('/')
                    val token = if (slash < 0) rest else rest.substring(0, slash)
                    val route = routes[token]
                    if (route == null) {
                        writeEmpty(out, 404, "Not Found")
                        return
                    }
                    val targetPath = if (slash < 0) "/" else rest.substring(slash)
                    relay(method, route.origin + targetPath, route.headers, requestHeaders["range"], out)
                } catch (t: Throwable) {
                    Log.w(TAG, "Header proxy request failed: ${t.message}")
                }
            }
        }

        private fun connect(
            url: URL,
            method: String,
            headers: Map<String, String>,
            range: String?
        ): HttpURLConnection {
            val conn = url.openConnection() as HttpURLConnection
            conn.instanceFollowRedirects = false
            conn.connectTimeout = 15_000
            conn.readTimeout = 30_000
            conn.requestMethod = method
            conn.setRequestProperty("Accept-Encoding", "identity")
            for ((key, value) in headers) conn.setRequestProperty(key, value)
            if (range != null) conn.setRequestProperty("Range", range)
            return conn
        }

        private fun relay(
            method: String,
            target: String,
            headers: Map<String, String>,
            range: String?,
            out: OutputStream
        ) {
            var url = URL(target)
            var conn = connect(url, method, headers, range)
            var redirects = 0
            // Follow redirects here (including http <-> https) so every hop carries the headers.
            while (conn.responseCode in 300..399 && redirects < MAX_REDIRECTS) {
                val location = conn.getHeaderField("Location") ?: break
                conn.disconnect()
                url = URL(url, location)
                conn = connect(url, method, headers, range)
                redirects++
            }
            try {
                val code = conn.responseCode
                val head = StringBuilder()
                head.append("HTTP/1.1 ").append(code).append(' ')
                    .append(conn.responseMessage ?: "OK").append("\r\n")
                for (name in listOf(
                    "Content-Type", "Content-Length", "Content-Range",
                    "Accept-Ranges", "Last-Modified", "ETag"
                )) {
                    val value = conn.getHeaderField(name)
                    if (value != null) head.append(name).append(": ").append(value).append("\r\n")
                }
                head.append("Connection: close\r\n\r\n")
                out.write(head.toString().toByteArray(Charsets.ISO_8859_1))
                if (method != "HEAD") {
                    val body: InputStream? = if (code >= 400) conn.errorStream else conn.inputStream
                    body?.use { it.copyTo(out, 64 * 1024) }
                }
                out.flush()
            } finally {
                conn.disconnect()
            }
        }

        private fun readHttpLine(input: InputStream): String? {
            val sb = StringBuilder()
            while (true) {
                val b = input.read()
                if (b < 0) return if (sb.isEmpty()) null else sb.toString()
                if (b == 10) break
                if (b != 13) sb.append(b.toChar())
                if (sb.length > 16_384) return null
            }
            return sb.toString()
        }

        private fun writeEmpty(out: OutputStream, code: Int, message: String) {
            out.write(
                "HTTP/1.1 $code $message\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    .toByteArray(Charsets.ISO_8859_1)
            )
            out.flush()
        }
    }
}
'''

if holder_path.is_file() and MARKER in holder_path.read_text():
    print("Gx1CallerHeaders.kt already present.")
else:
    holder_path.write_text(HOLDER)
    print(f"Wrote {holder_path}.")

# ---------------------------------------------------------------------------
# 2. MainActivity: capture headers from the intent; Media3 sends them.
# ---------------------------------------------------------------------------
s = activity_path.read_text()
if MARKER in s:
    print("MainActivity already has caller-header support.")
else:
    class_match = re.search(r"class\s+MainActivity\s*:\s*AppCompatActivity\(\)\s*\{[^\n]*\n", s)
    if not class_match:
        raise SystemExit("Could not find 'class MainActivity : AppCompatActivity() {'")
    if not re.search(r"\bvar\s+mediaUri\s*:\s*(?:android\.net\.)?Uri\?", s):
        raise SystemExit("Could not find the 'mediaUri' property the header scope depends on")

    helpers = '''
    // GX1_INTENT_HEADERS: HTTP headers supplied by the calling app (e.g. CinePlanetEX)
    // with ACTION_VIEW. Stored in Gx1CallerHeaders and sent only for the caller's URI.
    private fun gx1CaptureIntentHeaders(source: android.content.Intent?) {
        if (source == null) return
        val data = source.data ?: return
        val parsed = try {
            gx1ParseIntentHeaders(source)
        } catch (t: Throwable) {
            android.util.Log.w("GX1Headers", "Could not read caller headers", t)
            emptyMap()
        }
        com.example.gx1player.playback.Gx1CallerHeaders.set(data.toString(), parsed)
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
            val current = mediaUri?.toString()
            if (com.example.gx1player.playback.Gx1CallerHeaders.isCallerUriBusyInLibVlc(current)) {
                // LibVLC is already streaming this caller URI; don't open a competing connection.
                throw java.io.IOException("GX1: caller URI is playing in LibVLC; Media3 stays off it")
            }
            val headers = com.example.gx1player.playback.Gx1CallerHeaders.headersFor(current)
            if (headers.isNotEmpty()) spec.withAdditionalHeaders(headers) else spec
        }
        return androidx.media3.exoplayer.source.DefaultMediaSourceFactory(
            androidx.media3.datasource.DefaultDataSource.Factory(this, headerAware),
            androidx.media3.extractor.DefaultExtractorsFactory()
        )
    }

'''
    s = s[: class_match.end()] + helpers + s[class_match.end():]
    class_start = class_match.start()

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
        body_open = class_start + new_intent.end()
        # Capture first, so a new stream never starts loading with the previous caller's headers.
        next_line = s.find("\n", body_open)
        indent = re.match(r"[ \t]*", s[next_line + 1:]).group(0) or "        "
        s = s[: next_line + 1] + indent + f"gx1CaptureIntentHeaders({param})\n" + s[next_line + 1:]
        print(f"Hooked onNewIntent({param}).")
    else:
        print("MainActivity has no onNewIntent; headers are read in onCreate only.")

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

    activity_path.write_text(s)
    print(f"Media3: {len(builders)} player builder(s) send caller headers.")

# ---------------------------------------------------------------------------
# 3. Gx1LibVlcEngine: open through the proxy when needed, add UA/Referer options.
# ---------------------------------------------------------------------------
e = engine_path.read_text()
if "Gx1CallerHeaders" in e:
    print("Gx1LibVlcEngine already has caller-header support.")
else:
    open_match = re.search(r"fun\s+open\(\s*uri\s*:\s*Uri\b[^)]*\)\s*\{", e)
    if not open_match:
        raise SystemExit("Could not find 'fun open(uri: Uri, ...)' in Gx1LibVlcEngine")
    open_body = open_match.end()

    media_new_re = re.compile(r"Media\(\s*libVlc\s*,\s*uri\s*\)")
    if not media_new_re.search(e, open_body):
        raise SystemExit("Could not find 'Media(libVlc, uri)' in Gx1LibVlcEngine.open")
    # libVlcUri returns content/file URIs unchanged, so every such call can go through it.
    e, media_count = media_new_re.subn("Media(libVlc, Gx1CallerHeaders.libVlcUri(uri))", e)

    assign = re.compile(r"mediaPlayer\.(?:media\s*=\s*media\b|setMedia\(\s*media\s*\))").search(e, open_body)
    if not assign:
        raise SystemExit("Could not find 'mediaPlayer.media = media' in Gx1LibVlcEngine.open")
    e = insert_before_line(e, assign.start(), "Gx1CallerHeaders.addLibVlcOptions(media, uri)")

    # Single-connection rule: Media3 stays off the caller URI while LibVLC plays it.
    # This needs a release() hook to clear the flag; without one, skip the rule rather
    # than risk blocking Media3 after LibVLC is gone.
    release_match = re.search(r"fun\s+release\(\s*\)\s*\{", e)
    if release_match:
        assign = re.compile(r"mediaPlayer\.(?:media\s*=\s*media\b|setMedia\(\s*media\s*\))").search(e, open_body)
        e = insert_before_line(e, assign.start(), "Gx1CallerHeaders.libVlcOpened(uri)")
        release_match = re.search(r"fun\s+release\(\s*\)\s*\{", e)
        e = insert_after_line(e, release_match.end() - 1, "    Gx1CallerHeaders.libVlcReleased()")
        print("LibVLC: Media3 stays off the caller URI while LibVLC plays it.")
    else:
        print("Gx1LibVlcEngine has no release(); single-connection rule not installed.")

    engine_path.write_text(e)
    print(f"LibVLC: {media_count} Media(libVlc, uri) call(s) routed; User-Agent/Referer sent as media options.")

print("Caller-header support added to Media3 and LibVLC playback.")
