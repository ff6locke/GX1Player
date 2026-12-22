#!/usr/bin/env python3
"""Register GX1 Player as an Android video Open with / default app handler."""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

root_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
manifest = root_dir / "app/src/main/AndroidManifest.xml"
if not manifest.is_file():
    raise SystemExit(f"Android manifest not found: {manifest}")

ET.register_namespace("android", "http://schemas.android.com/apk/res/android")
A = "{http://schemas.android.com/apk/res/android}"
tree = ET.parse(manifest)
root = tree.getroot()
app = root.find("application")
if app is None:
    raise SystemExit("Manifest has no <application> element")

launcher = None
for tag in ("activity", "activity-alias"):
    for component in app.findall(tag):
        for filt in component.findall("intent-filter"):
            actions = [x.get(A + "name") for x in filt.findall("action")]
            cats = [x.get(A + "name") for x in filt.findall("category")]
            if "android.intent.action.MAIN" in actions and "android.intent.category.LAUNCHER" in cats:
                launcher = component
                break
        if launcher is not None:
            break
    if launcher is not None:
        break
if launcher is None:
    raise SystemExit("Could not identify the launcher activity for video intent registration")

VIEW = "android.intent.action.VIEW"
DEFAULT = "android.intent.category.DEFAULT"
BROWSABLE = "android.intent.category.BROWSABLE"
video_mimes = [
    "video/*",
    "video/mp4",
    "video/x-matroska",
    "video/webm",
    "video/quicktime",
    "video/mpeg",
    "video/3gpp",
    "video/x-msvideo",
    "video/x-flv",
    "video/x-ms-wmv",
    "video/mp2t",
    "video/ogg",
]
def has_video_handler():
    for f in launcher.findall("intent-filter"):
        actions = [x.get(A + "name") for x in f.findall("action")]
        cats = [x.get(A + "name") for x in f.findall("category")]
        mimes = [x.get(A + "mimeType") for x in f.findall("data")]
        if VIEW in actions and DEFAULT in cats and any(m and m.startswith("video/") for m in mimes):
            return True
    return False

if not has_video_handler():
    f = ET.SubElement(launcher, "intent-filter")
    ET.SubElement(f, "action", {A + "name": VIEW})
    ET.SubElement(f, "category", {A + "name": DEFAULT})
    ET.SubElement(f, "category", {A + "name": BROWSABLE})
    for mime in video_mimes:
        ET.SubElement(f, "data", {A + "mimeType": mime})
    # Explicit schemes allow file-manager and content-provider video links.
    ET.SubElement(f, "data", {A + "scheme": "content"})
    ET.SubElement(f, "data", {A + "scheme": "file"})

tree.write(manifest, encoding="utf-8", xml_declaration=True)
# Reparse and verify the written manifest.
ET.parse(manifest)
if not has_video_handler():
    raise SystemExit("Video VIEW intent-filter verification failed")
print("Registered Android ACTION_VIEW video MIME handling on the launcher activity.")
