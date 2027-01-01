from collections import Counter

from . import prose
from .allow import guard_command
from .config import GUARD_ROOT, enabled, for_path, trusted_repo
from .state import load

PROMPT = (
    "agent-guard: before you reply, ask yourself: Is this too much text? Will this confuse the user? "
    "Will this overwhelm the user? If yes, cut it down to what the user needs. "
    "Lead with one plain answer. Hold details until asked."
)
HABIT = "agent-guard: fix this habit first. You missed it in {count} of your last {total} replies:"
RULES = {
    "reply_words": "Use at most {} words.",
    "hard_words": "Keep rare words of 3+ syllables under {:.0%} of all words.",
    "sentence_words": "Keep each sentence to {} words or fewer.",
    "breath_words": "Pause within {} words, as if read aloud. Commas, new lines and bullets are pauses.",
    "line_ideas": "Put at most {} clauses on one line. Split with new lines or bullets.",
    "idea_words": "Use at most {} words per clause on average. Cut filler.",
    "gap": "Keep each word within {} words of the word it modifies.",
    "block_words": "Keep each paragraph or list to {} words.",
    "block_lines": "Keep each paragraph or list to {} lines. Separate them with blank lines.",
    "peak_live": "Keep at most {} topics active at once. Finish one before starting another.",
    "code_spans": "Use at most {} inline code terms. Use plain words instead.",
}
MANTRAS = (
    "\nMantras that support these axioms (context only; do not translate):\n"
    "अनिश्चिता यथा रज्जुरन्धकारे विकल्पिता ।\n"
    "सर्पधारादिभिर्भावैस्तद्वदात्मा विकल्पितः ॥\n"
    "निश्चितायां यथा रज्ज्वां विकल्पो विनिवर्तते ।\n"
    "रज्जुरेवेति चाद्वैतं तद्वदात्मविनिश्चयः ॥\n"
    "एष सर्वेषु भूतेषु गूढोऽऽत्मा न प्रकाशते ।\n"
    "दृश्यते त्वग्र्यया बुद्ध्या सूक्ष्मया सूक्ष्मदर्शिभिः ॥\n"
    "यच्छेद्वाङ्मनसी प्राज्ञस्तद्यच्छेज्ज्ञान आत्मनि ।\n"
    "ज्ञानमात्मनि महति नियच्छेत्तद्यच्छेच्छान्त आत्मनि ॥\n"
)
FEEDBACK = ("agent-guard: if a flaky test, broken script or stale doc slows you down, save it for the user with "
            f"`{guard_command('feedback', 'add', '--as', '<app>', '--repo', '<the repo it is about>')}`.")


def axioms() -> str:
    try:
        readme = (GUARD_ROOT / "README.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    return readme.partition("## Principles")[2].partition("\n3. ")[0].strip()


def self_prompt() -> str:
    text = axioms()
    return f"agent-guard: share these axioms:\n{text}\n{MANTRAS}" if text else ""


SELF = self_prompt()
UNTRUSTED = ("agent-guard: {root} is not in trusted_repos, so verification that runs repository code asks first. "
             "Before you edit, ask the user whether to add it to trusted_repos in ~/.agents/guard.toml.")


def rule(limits: dict, key: str) -> str:
    return f"- {RULES[key].format(limits[key])}" if key in RULES else f"- {key} <= {limits[key]}"


def coaching(limits: dict, app: str) -> str:
    past = load(prose.habits_file(app), [])
    seen = Counter(key for missed in past for key in missed if key in limits)
    key, count = next(iter(seen.most_common(1)), ("", 0))
    if count > 1:
        return f"{HABIT.format(count=count, total=len(past))}\n{rule(limits, key)}"
    return rule(limits, "reply_words") if "reply_words" in limits else ""


def prompt(cwd: str, app: str) -> str:
    cfg = for_path(cwd or ".")
    if not enabled(cfg, "brevity"):
        return ""
    limits = load(prose.limits_file(cfg["root"]), {}) if enabled(cfg, "prose") else {}
    if not limits or not isinstance(limits, dict):
        return PROMPT
    command = prose.check_command(prose.split(prose.configured(cfg)))
    tail = prose.draft_hint(command, "\n\nRun strata freely as needed; for a long reply")
    return f"{PROMPT}\n{coaching(limits, app)}{tail}"


def session_prompt(cwd: str) -> str:
    cfg = for_path(cwd or ".")
    prose.warm(cfg)
    note = UNTRUSTED.format(root=cfg["root"].as_posix()) if cfg["root"] and not trusted_repo(cfg) else ""
    return "\n".join(t for t in (SELF if enabled(cfg, "self") else "", FEEDBACK if enabled(cfg, "feedback") else "", note) if t)
