import re
from pathlib import Path

p = Path("offline_walkforward_v7.py")
txt = p.read_text(encoding="utf-8")

# 1) policy import swap (robust: replace any PolicyV2... import line)
txt = re.sub(
    r"^from bot_core\.learning\.[^\n]*policy[^\n]* import [A-Za-z0-9_]+.*$",
    "from bot_core.learning.policy_v3_softguard import PolicyV3SoftGuard",
    txt,
    flags=re.M,
)

# 2) ensure bump_reason import exists (add near other learning imports)
if "bump_reason" not in txt:
    # try insert after other bot_core.learning imports
    m = re.search(r"^(from bot_core\.learning\.[^\n]+\n)+", txt, flags=re.M)
    if m:
        block = m.group(0).rstrip("\n")
        block += "\nfrom bot_core.learning.policy_debug_v1 import bump_reason\n"
        txt = txt[: m.start()] + block + txt[m.end() :]
    else:
        # fallback: add after standard imports
        txt = txt.replace(
            "from collections import Counter\n",
            "from collections import Counter\nfrom bot_core.learning.policy_debug_v1 import bump_reason\n",
            1,
        )

# 3) policy instance
txt = re.sub(r"policy\s*=\s*[A-Za-z0-9_]+\(\)", "policy = PolicyV3SoftGuard()", txt)

# 4) add block_reasons dict near counters inside main()
# Find the first occurrence of reason_counter = Counter() and insert block_reasons after it
if "block_reasons" not in txt:
    txt = txt.replace(
        "reason_counter = Counter()",
        "reason_counter = Counter()\n    block_reasons = {}",
        1,
    )

# 5) on policy block, collect reasons
# Replace the simplest pattern:
# if not decision.allow:
#     blocked += 1
#     ...
#     continue
pattern = r"(if not decision\.allow:\n)(\s+blocked \+= 1\n)"
if re.search(pattern, txt):
    txt = re.sub(
        pattern,
        r"\1\2\2".replace(
            "\2\2",
            "\2    block_reasons = bump_reason(block_reasons, decision.reason)\n",
        ),
        txt,
        count=1,
    )

# If the above didn't match (format differs), do a more general inject:
if "bump_reason(block_reasons" not in txt:
    txt = re.sub(
        r"(if not decision\.allow:\n)(\s+blocked \+= 1\n)(\s+.*\n)*?(\s+continue\n)",
        r"\1\2    block_reasons = bump_reason(block_reasons, decision.reason)\n\4",
        txt,
        count=1,
    )

# 6) print block reasons near end summary print
if "Block reasons:" not in txt:
    txt = txt.replace(
        'print("Strategy picks:", dict(strat_counter))',
        'print("Strategy picks:", dict(strat_counter))\n    print("Block reasons:", block_reasons)',
        1,
    )

p.write_text(txt, encoding="utf-8")
print("✅ Patched offline_walkforward_v7.py")
