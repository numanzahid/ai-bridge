"""Bundled icons as data URIs, so clients need no public, token-free URL to show them."""
import base64
from pathlib import Path

from mcp.types import Icon


def icons():
    found = []
    for size in (128, 48):
        path = Path(__file__).with_name('assets') / f'icon-{size}.png'
        if path.is_file():
            data = base64.b64encode(path.read_bytes()).decode()
            found.append(Icon(src=f'data:image/png;base64,{data}', mime_type='image/png', sizes=[f'{size}x{size}']))
    return found or None
