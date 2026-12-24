"""Copy this directory anywhere and install it as a standalone plugin."""
from collections import Counter
import re


def register(api):
    def propose(argument, config):
        if not argument.strip():
            print("Usage: /word-report TEXT")
            return
        try:
            key = api.propose("report", [
                "Count the words in the supplied text, ignoring case",
                "Summarize the saved counts and list the three most frequent words",
            ], {"text": argument})
        except ValueError as exc:
            print(f"Cannot propose word report: {exc}")
            return
        print(f"Proposed word report {key}. Review with /plugin pending.")

    api.command("/word-report", propose, spec="/word-report TEXT",
                description="Propose a local word frequency report",
                help_lines=("  /word-report TEXT   Count words with an approval and a checkpoint.",))
    api.job("report", report)


def report(step):
    if step.index == 0:
        words = re.findall(r"\w+", step.payload["text"].casefold())
        step.progress(f"Counted {len(words)} words.")
        return dict(Counter(words))
    counts = step.previous
    top = sorted(counts, key=lambda word: (-counts[word], word))[:3]
    step.progress("Built the report from saved counts.")
    return {"total": sum(counts.values()), "unique": len(counts),
            "top": [{"word": word, "count": counts[word]} for word in top]}
