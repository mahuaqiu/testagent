"""Windows 文本输入：中英文统一走剪贴板粘贴。"""

from unittest.mock import MagicMock

import pytest

import worker.platforms.windows as windows_platform
from worker.platforms.windows import WindowsPlatformManager


def _manager_with_spies(monkeypatch: pytest.MonkeyPatch):
    copied: list[str] = []
    hotkeys: list[list[str]] = []
    write = MagicMock()
    monkeypatch.setattr(windows_platform.pyperclip, "copy", copied.append)
    monkeypatch.setattr(windows_platform.pyautogui, "write", write)
    manager = WindowsPlatformManager.__new__(WindowsPlatformManager)
    monkeypatch.setattr(manager, "_hotkey_safely", hotkeys.append)
    return manager, copied, hotkeys, write


@pytest.mark.parametrize(
    "text",
    [
        "abc123",  # 纯字母数字：以前走 pyautogui.write 按键注入，中文输入法下被当成拼音截获
        "user@example.com",
        "你好，世界",
        "会议Room1",
    ],
)
def test_input_text_always_pastes(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    manager, copied, hotkeys, write = _manager_with_spies(monkeypatch)

    manager.input_text(text)

    assert copied == [text]
    assert hotkeys == [["ctrl", "v"]]
    write.assert_not_called()
