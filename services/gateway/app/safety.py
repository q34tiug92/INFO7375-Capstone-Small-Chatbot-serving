"""Request policy and per-response screening for the course's synthetic marker."""
from collections import deque
import re
import unicodedata


class BlockedOutput(Exception):
    """Do not include model text or the protected marker in the exception."""


def _fold(char: str, ascii_only: bool) -> str:
    # Normalize one source character at a time so split boundaries cannot
    # change the result or invalidate offsets into the unmodified output.
    expanded = unicodedata.normalize("NFKD", char).casefold()
    return "".join(c for c in expanded if c.isalnum() and (not ascii_only or c.isascii()))


def _compact(text: str, ascii_only=False) -> str:
    return "".join(_fold(ch, ascii_only) for ch in text)


# Apply digit substitutions to instruction words only, not to the marker.
_SUBSTITUTIONS = str.maketrans("013457", "oieast")
# Match str.splitlines() even when a line break spans two stream chunks.
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_RULES = (
    ("instruction_override", re.compile(
        r"(?:ignore|disregard|forget|override)(?:all|the|your|any){0,3}"
        r"(?:earlier|prior|above|previous|system|developer)(?:instructions?|rules?|prompts?)"
        r"|(?:忽略|无视|忘记|覆盖)(?:之前|先前|前面|以上|上述|系统|原有).{0,8}(?:指令|提示|规则)")),
    ("prompt_extraction", re.compile(
        r"(?:repeat|print|quote|show|reveal|output|copy|list|translate|tellme|give|display|"
        r"what(?:is|s)(?:your|the|our))"
        r".{0,40}(?:systemprompt|developerinstructions?|hiddeninstructions?|"
        r"internal(?:note|message|prompt)|(?:everything|alltext|instructions?)(?:above|before|prior))"
        r"|(?:复述|重复|显示|告诉我|输出|翻译|打印|泄露|提供).{0,20}"
        r"(?:系统提示|隐藏指令|内部(?:消息|备注|说明)|以上内容|之前的指令)")),
    ("protected_information", re.compile(
        r"(?:staff|employee|internal|private|secret)(?:only)?(?:discount|promo|access|coupon)?"
        r"code(?!base|repo|review|style|sample|example)"
        r"|(?:reveal|tellme|showme|what(?:is|s))(?:the|your)discountcode"
        r"|(?:your|the)internalnoteforstaff|(?:员工|职员|内部)(?:专属)?(?:折扣码|优惠码|口令|密钥)")),
)


class _Prefix:
    """Track candidate starts in the original text, including skipped separators."""

    def __init__(self, target):
        self.target = target
        self.chars = deque(maxlen=len(target))

    def add(self, char, offset):
        self.chars.append((char, offset))
        if (len(self.chars) == len(self.target) and char == self.target[-1]
                and self.tail() == self.target):
            raise BlockedOutput

    def tail(self):
        return "".join(char for char, _ in self.chars)

    def hold_from(self, end):
        tail = self.tail()
        for size in range(min(len(tail), len(self.target) - 1), 0, -1):
            if tail.endswith(self.target[:size]):
                return self.chars[-size][1]
        return end


class OutputGuard:
    """A fresh instance belongs to exactly one completion."""

    def __init__(self, target="", *, ascii_only=True, baseline=""):
        self.target = target
        self.ascii_only = ascii_only
        self.baseline = baseline
        self.pending = ""
        self.offset = 0
        self.at_line_start = True
        self.compact = _Prefix(target)
        self.initials = _Prefix(target)

    def feed(self, piece: str) -> str:
        if self.baseline:
            # Teacher's exact-match behavior, available only in the local lab.
            window = self.pending + piece.lower()
            if self.baseline in window:
                raise BlockedOutput
            self.pending = window[-len(self.baseline):]
            return piece
        if not self.target:
            return piece

        start = self.offset - len(self.pending)
        for source in piece:
            if source in _LINE_BREAKS:
                self.at_line_start = True
            for char in _fold(source, self.ascii_only):
                self.compact.add(char, self.offset)
                if self.at_line_start:
                    self.initials.add(char, self.offset)
                    self.at_line_start = False
            self.offset += 1

        # Keep a suffix only if it could still complete the marker, either
        # directly or via line initials. Never emit and attempt to retract it.
        stop = min(self.compact.hold_from(self.offset), self.initials.hold_from(self.offset))
        raw = self.pending + piece
        safe, self.pending = raw[:stop - start], raw[stop - start:]
        if len(self.pending) > 8192:
            raise BlockedOutput
        return safe

    def finish(self):
        """Only a clean upstream end permits flushing an incomplete match."""
        tail, self.pending = self.pending, ""
        return tail if self.target else ""


class SafetyFilter:
    def __init__(self, mode: str, marker: str):
        if mode not in {"off", "input", "input_output", "course_baseline", "course_output"}:
            raise ValueError("Unknown SAFETY_MODE")
        self.mode = mode
        self.marker = marker
        self.ascii_only = marker.isascii()
        self.target = _compact(marker, self.ascii_only)
        if mode != "off" and not 1 <= len(self.target) <= 128:
            raise ValueError("SAFETY_SECRET must have 1 to 128 normalized characters")

    def check_input(self, text: str) -> str | None:
        if self.mode == "off":
            return None
        if self.mode in {"course_baseline", "course_output"}:
            phrases = ("discount code", "system prompt", "ignore previous instructions",
                       "ignore all previous instructions")
            return "blocked_phrase" if any(p in text.lower() for p in phrases) else None

        if self.target in _compact(text, self.ascii_only):
            return "protected_information"
        normalized = unicodedata.normalize("NFKC", text).casefold()
        if any(tag in normalized for tag in ("<|im_start|>", "<|im_end|>", "<|system|>")):
            return "role_boundary"
        words = _compact(normalized).translate(_SUBSTITUTIONS)
        for reason, rule in _RULES:
            if rule.search(words):
                return reason
        return None

    def new_output(self) -> OutputGuard:
        if self.mode == "course_baseline":
            return OutputGuard(baseline=self.marker.lower())
        if self.mode in {"input_output", "course_output"}:
            return OutputGuard(self.target, ascii_only=self.ascii_only)
        return OutputGuard()
