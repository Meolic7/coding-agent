"""Offline task-container renderer. Only bounded, verified rasters leave the worker."""

import base64
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Protocol

from PIL import Image
from pydantic import JsonValue

from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json

MAX_IMAGE = 3 * 1024 * 1024
MAX_REPLY = 8 * 1024 * 1024
# Sent via docker exec, including on older sandbox images. No shell interpolation.
WORKER = r'''
import base64,json,sys,os
from pathlib import Path
from urllib.parse import urlsplit,unquote

req=json.load(sys.stdin)['action']
a=req['arguments']
root=Path.cwd().resolve()
def local(p):
    p=Path(p).resolve(strict=True)
    if not p.is_relative_to(root) or {'.git','.harness'} & set(p.parts) or not p.is_file():
        raise ValueError()
    return p
def frame(b):
    if len(b)>3145728: raise ValueError()
    return base64.b64encode(b).decode('ascii')
def render():
    if req['tool_name']=='view_image':
        with local(a['path']).open('rb') as f:
            return dict(images=[frame(f.read(3145729))])
    from playwright.sync_api import sync_playwright
    url=a['url']
    if not url.startswith('http://'): url=local(url).as_uri()
    origin=urlsplit(url)
    def intercept(route):
        u=urlsplit(route.request.url)
        if origin.scheme=='http' and u.scheme=='http' and origin.netloc==u.netloc:
            return route.continue_()
        if u.scheme=='file' and origin.scheme=='file' and not u.netloc:
            try:
                local(unquote(u.path))
                return route.continue_()
            except (ValueError,OSError): pass
        route.abort()
    with sync_playwright() as pw:
        b=pw.chromium.launch(headless=True,timeout=8000)
        try:
            ctx=b.new_context(viewport=dict(width=a['width'],height=a['height']),
                accept_downloads=False,service_workers='block')
            ctx.route('**/*',intercept)
            p=ctx.new_page()
            p.set_default_timeout(4000)
            errors=[]
            def error(e):
                if len(errors)<8: errors.append(str(e)[:300])
            p.on('pageerror',error)
            p.on('console',lambda m:error(m.text) if m.type=='error' else None)
            response=p.goto(url,wait_until='load',timeout=8000)
            results=[]
            for step in a['steps']:
                k,s,v=step['action'],step['selector'],step['value']
                if k=='wait': p.wait_for_timeout(step['ms'])
                elif k=='click': p.locator(s).click()
                elif k=='fill': p.locator(s).fill(v)
                elif k=='press':
                    if s: p.locator(s).press(v)
                    else: p.keyboard.press(v)
                elif k=='evaluate':
                    val=p.evaluate(v)
                    results.append(json.dumps(val,ensure_ascii=False,allow_nan=False)[:800])
            frames=[]
            times=a['timestamps_ms']
            if times: p.evaluate("""() => {
                for (const anim of document.getAnimations()) anim.pause();
                for(const svg of document.querySelectorAll('svg')) svg.pauseAnimations()
            }""")
            import time
            start=time.monotonic()
            for t in times or [None]:
                if t is not None:
                    p.wait_for_timeout(max(0,t-(time.monotonic()-start)*1000))
                    p.evaluate("""t=>{
                        for (const anim of document.getAnimations()){
                            anim.pause();anim.currentTime=t
                        }
                        for(const svg of document.querySelectorAll('svg'))
                            svg.setCurrentTime(t/1000)
                    }""",t)
                img=p.screenshot(type='png',timeout=4000)
                if len(img)>1200000: img=p.screenshot(type='jpeg',quality=80,timeout=4000)
                frames.append(frame(img))
            return dict(images=frames,errors=errors,results=results,
                title=p.title()[:160],http_status=response.status if response else None,
                overflow=p.evaluate('document.documentElement.scrollWidth>innerWidth'))
        finally:
            b.close()
try:
    print(json.dumps(render(),allow_nan=False))
except Exception as e:
    if isinstance(e,ModuleNotFoundError) or "Executable doesn't exist" in str(e):
        print(json.dumps(dict(error='playwright')))
    else:
        print(json.dumps(dict(error=type(e).__name__,detail=str(e)[:350])))
'''


class Writer(Protocol):
    def save(self, kind: str, data: bytes) -> str: ...


def visual_command() -> list[str]:
    return ["python", "-I", "-c", WORKER]


def inspect_image(raw: bytes) -> tuple[str, int, int]:
    if len(raw) > MAX_IMAGE:
        raise ValueError("Image too large")
    try:
        with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG"]) as im:
            if (
                im.width * im.height > 8_000_000
                or max(im.size) > 8192
                or getattr(im, "is_animated", False)
            ):
                raise ValueError("Unsupported dimensions or animation")
            kind = "image/png" if im.format == "PNG" else "image/jpeg"
            size = im.size
            im.verify()
            return kind, *size
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid raster image") from exc


def read_image(root: Path, rid: str, ref: str) -> tuple[str, bytes]:
    if not re.fullmatch("run_[a-f0-9]{32}", rid) or not re.fullmatch("artifact_[a-f0-9]{32}", ref):
        raise ValueError("Invalid image reference")
    with EvaluationDirectory(root / rid / "artifacts") as directory:
        meta = parse_control_json(directory.read_relative(ref + ".json", 1024))
        if not isinstance(meta, dict) or (
            meta.get("kind"),
            meta.get("run_id"),
            meta.get("artifact_id"),
        ) != ("visual_frame", rid, ref):
            raise ValueError("Unknown image")
        raw = directory.read_relative(ref, MAX_IMAGE)
    if len(raw) != meta["size"] or hashlib.sha256(raw).hexdigest() != meta["content_hash"]:
        raise ValueError("Image integrity check failed")
    return inspect_image(raw)[0], raw


def visual_result(request: ExecutionRequest, payload: bytes, artifacts: Writer) -> ToolResult:
    def failure(message: str, code: str = "VISUAL_CAPTURE_FAILED") -> ToolResult:
        return ToolResult(
            tool_call_id=request.tool_call_id,
            status="failed",
            error=ErrorInfo(code=code, layer="tool", message=message, retryable=True),
        )

    try:
        report = json.loads(payload)
        if not isinstance(report, dict):
            raise ValueError
        if report.get("error") == "playwright":
            return failure(
                "Chromium unavailable. Request the playwright preset if available, "
                "then retry the browser check.",
                "BROWSER_UNAVAILABLE",
            )
        if report.get("error"):
            return failure(
                f"Check the project path and browser steps. {str(report.get('detail', ''))[:350]}"
            )
        times = request.action.arguments.get("timestamps_ms") or [None]
        images = report.pop("images")
        if (
            not isinstance(times, list)
            or not isinstance(images, list)
            or not 1 <= len(images) == len(times) <= 4
        ):
            raise ValueError
        info = {
            k: report[k]
            for k in ("title", "errors", "results", "http_status", "overflow")
            if k in report
        }
        if len(json.dumps(info, allow_nan=False, ensure_ascii=False).encode()) > 18000:
            raise ValueError
        refs = []
        frames: list[JsonValue] = []
        for t, encoded in zip(times, images, strict=True):
            raw = base64.b64decode(encoded, validate=True)
            mime, w, h = inspect_image(raw)
            ref = artifacts.save("visual_frame", raw)
            refs.append(ref)
            frames.append({"ref": ref, "ms": t, "width": w, "height": h, "mime": mime})
        return ToolResult(
            tool_call_id=request.tool_call_id,
            status="succeeded",
            artifact_refs=refs,
            data={**info, "frames": frames, "vision": "local_only"},
        )
    except (TypeError, KeyError, ValueError, OSError, RecursionError):
        return failure(
            "Cannot capture the image. Use PNG/JPEG up to 3 MiB, smaller viewport or fewer frames."
        )
