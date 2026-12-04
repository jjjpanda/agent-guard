from .config import GUARD_ROOT, enabled, for_path

PROMPT = (
    "agent-guard: before you reply, ask yourself: Is this too much text? Will this confuse the user? "
    "Will this overwhelm the user? If yes, cut it down to what the user needs."
)
MANTRAS = (
    "Mantras that support these axioms (context only; do not translate):\n"
    "अनिश्चिता यथा रज्जुरन्धकारे विकल्पिता । "
    "सर्पधारादिभिर्भावैस्तद्वदात्मा विकल्पितः ॥ "
    "निश्चितायां यथा रज्ज्वां विकल्पो विनिवर्तते । "
    "रज्जुरेवेति चाद्वैतं तद्वदात्मविनिश्चयः ॥\n"
    "एष सर्वेषु भूतेषु गूढोऽऽत्मा न प्रकाशते । "
    "दृश्यते त्वग्र्यया बुद्ध्या सूक्ष्मया सूक्ष्मदर्शिभिः ॥ "
    "यच्छेद्वाङ्मनसी प्राज्ञस्तद्यच्छेज्ज्ञान आत्मनि । "
    "ज्ञानमात्मनि महति नियच्छेत्तद्यच्छेच्छान्त आत्मनि ॥"
)


def axioms() -> str:
    try:
        readme = (GUARD_ROOT / "README.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    return readme.partition("## Principles")[2].partition("\n## ")[0].strip()


def self_prompt() -> str:
    text = axioms()
    return f"agent-guard: share these axioms:\n{text}\n{MANTRAS}" if text else ""


SELF = self_prompt()


def prompt(cwd: str) -> str:
    return PROMPT if enabled(for_path(cwd or "."), "brevity") else ""


def session_prompt(cwd: str) -> str:
    return SELF if enabled(for_path(cwd or "."), "self") else ""
