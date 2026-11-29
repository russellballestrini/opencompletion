"""Walk activities with no model: our engine (activity_engine.py) driven by
dice, to find what reading the YAML (activity_yaml_validator.py) cannot.

    python activity_walk.py research/activity*.yaml
    python activity_walk.py --walks 40 --turns 200 research/activity52-vault-heist.yaml

Each walk starts an activity & answers every question: the classifier's
place is taken by a bucket picked at random, the learner's by words one
might type (numbers, tiles, yes/no, a word from the question, a value the
step's own scripts & transitions read from metadata or compare to). Step
scripts really run; feedback & translation are stubs. Reported per file:

- a script or the engine raising (step, bucket, answer, the error);
- text shown to a learner with a template left unrendered (`{{`, `{%`) or
  a raw metadata name in it (`metadata.score` where `{{metadata.score}}`
  shows the value);
- steps no walk reached (a hint, not proof: the dice may have missed);
- how many walks reached the activity's end.

Exit 1 when any file raised. Seeded (`--seed`), so a finding repeats.
"""

import argparse
import contextlib
import io
import random
import re
import sys
import traceback

import yaml

import activity_engine
import activity_grading

ANSWERS = [
    "yes",
    "no",
    "help",
    "exit",
    "start",
    "1",
    "2",
    "3",
    "7",
    "42",
    "0",
    "-1",
    "A1",
    "B2",
    "C3",
    "J10",
    "rock",
    "north",
    "random",
    "Spanish",
    "I don't know",
    "",
    "   ",
    "🙂",
    "a b c",
    "3.14",
    "1,2",
    "x" * 300,
]

# A metadata name shown as it is written, not as its value: "metadata.score"
# outside a template (a script's own `metadata.get(...)` is never shown).
RAW_NAME = re.compile(r"(?<![\w.{\[])metadata\.[a-z_]\w*(?!\s*\()")
TEMPLATE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)

# What a step's scripts & transitions read from metadata, & the literals
# its scripts compare something to (`== "open"`, `in ("red", "blue")`).
SCRIPT_KEYS = ("pre_script", "processing_script", "post_script")
METADATA_NAME = re.compile(r"""metadata(?:\.get\(\s*["']|\[\s*["']|\.)([A-Za-z_]\w*)""")
NEVER_AN_ANSWER = {"get", "user_response", "language"}
LITERAL = re.compile(r"""(["'])([^"'\n]{1,40})\1""")
COMPARED = re.compile(
    r"""(?:[=!]=|\bin)\s*[(\[{]?\s*((?:["'][^"'\n]{1,40}["']\s*,?\s*)+)"""
)


class WalkIO(activity_engine.ActivityIO):
    def __init__(self, rng, findings):
        self.rng = rng
        self.findings = findings
        self.bucket = None
        self.where = ""
        self.state = None  # set by walk(): each step that speaks is reached

    def say(self, content, username="System", shown_as=None):
        if self.state is not None:
            self.findings["reached"].add((self.state.section_id, self.state.step_id))
        text = str(content)
        if "{{" in text or "{%" in text:
            self.findings["unrendered"].add((self.where, text[:160]))
        for name in RAW_NAME.findall(TEMPLATE.sub("", text)):
            self.findings["raw_names"].add((self.where, name))

    def notice(self, content, pause=None):
        pass

    def categorize(self, question, response, buckets, tokens_for_ai, model):
        self.bucket = self.rng.choice(list(buckets))
        return str(self.bucket)

    def translate(self, text, language, model):
        return text

    def feedback(self, *args, **kwargs):
        return "(feedback)"

    def feedback_prompts(self, *args, **kwargs):
        return [{"name": "Feedback", "content": "(feedback)"}]

    def run_script(self, metadata, script):
        env = {"__builtins__": __builtins__, "metadata": metadata}
        env["script_result"] = None
        exec(script, env, env)  # our own activity files, as the server runs them
        return env["script_result"]

    def complete(self, state, username, feedback_model):
        state.completed = True


def condition_values(node):
    """Every literal a transition's metadata_conditions compare to."""
    if isinstance(node, list):
        return [v for item in node for v in condition_values(item)]
    if not isinstance(node, dict):
        return []
    found = []
    for key, value in node.items():
        if key == "metadata_conditions" and isinstance(value, dict):
            found += [
                str(v)
                for v in value.values()
                if isinstance(v, (str, int, float)) and not isinstance(v, bool)
            ]
        else:
            found += condition_values(value)
    return found


def offered_answers(step, metadata):
    """Answers a step's own data offers: the value now held by each metadata
    name its scripts & transitions read (a vault's code, a secret word),
    & each literal they compare something to. Dice alone never guess a
    script's secret, so every step behind one looked unreachable."""
    scripts = "\n".join(str(step.get(k) or "") for k in SCRIPT_KEYS)
    reads = scripts + "\n" + yaml.safe_dump(step.get("transitions") or {})
    offered = []
    for name in dict.fromkeys(METADATA_NAME.findall(reads)):
        value = (metadata or {}).get(name)
        if name in NEVER_AN_ANSWER or isinstance(value, bool):
            continue
        if isinstance(value, (list, tuple)) and value:
            if all(isinstance(v, (str, int, float)) for v in value):
                offered.append(" ".join(str(v) for v in value))
        elif isinstance(value, (str, int, float)) and str(value).strip():
            offered.append(str(value))
    for literals in COMPARED.findall(scripts):
        offered.extend(m[1] for m in LITERAL.findall(literals))
    offered.extend(condition_values(step.get("transitions")))
    return list(dict.fromkeys(a for a in offered if len(a) <= 80))


def an_answer(rng, question, step=None, metadata=None, tried=None):
    """Something a learner might type: on a multiple-choice step, a few of
    its ids most times; an answer the step's own data offers
    (offered_answers) some times, one not yet in `tried` (what this step
    was already offered, any walk) before the rest, so each walk's own
    secret gets its turn; else a stock answer, or a word or number lifted
    from the question itself."""
    if step and activity_grading.is_multiple_choice(step) and rng.random() < 0.8:
        ids = [str(c.get("id")) for c in step.get("choices") or []]
        if ids:
            return ", ".join(rng.sample(ids, rng.randint(1, len(ids))))
    offered = offered_answers(step, metadata) if step else []
    fresh = [a for a in offered if tried is not None and a not in tried]
    if fresh and rng.random() < 0.5:
        tried.add(fresh[0])
        return fresh[0]
    if offered and rng.random() < 0.3:
        return rng.choice(offered)
    words = re.findall(r"[A-Za-z0-9']+", str(question))
    if words and rng.random() < 0.4:
        return rng.choice(words)
    return rng.choice(ANSWERS)


def steps_of(content):
    return {
        (section["section_id"], step["step_id"])
        for section in content["sections"]
        for step in section["steps"]
    }


def walk(content, rng, findings, turns):
    """One walk; True when it reached the activity's end."""
    first = content["sections"][0]
    state = activity_engine.MemoryState(
        first["section_id"],
        first["steps"][0]["step_id"],
        max_attempts=content.get("default_max_attempts_per_step", 3),
        metadata={"language": "English"},
    )
    walker = WalkIO(rng, findings)
    walker.state = state
    _, feedback_model = activity_engine.models_for(content, "MODEL_1")
    walker.where = f"{state.section_id}:{state.step_id}"
    findings["reached"].add((state.section_id, state.step_id))
    try:
        activity_engine.show_until_question(
            content, state, walker, "Walker", feedback_model
        )
    except Exception as error:
        findings["raised"].add((walker.where, "-", "(start)", describe(error)))
        return False
    for _ in range(turns):
        if state.completed:
            return True
        step = activity_engine.current_step(content, state)
        if not step:
            return True
        here = (state.section_id, state.step_id)
        findings["reached"].add(here)
        tried = findings.setdefault("tried", {}).setdefault(here, set())
        said = an_answer(
            rng, step.get("question", ""), step, state.dict_metadata, tried
        )
        walker.where = f"{here[0]}:{here[1]}"
        walker.bucket = None
        try:
            activity_engine.answer(content, state, said, "Walker", walker, "MODEL_1")
        except Exception as error:  # the finding itself
            findings["raised"].add(
                (walker.where, str(walker.bucket), said[:40], describe(error))
            )
            return False
        findings["reached"].add((state.section_id, state.step_id))
    return state.completed


def describe(error):
    last = traceback.extract_tb(error.__traceback__)[-1]
    return f"{type(error).__name__}: {str(error)[:140]} (line {last.lineno})"


def walk_file(path, walks, turns, seed):
    with open(path, encoding="utf-8") as handle:
        content = yaml.safe_load(handle)
    findings = {"raised": set(), "unrendered": set(), "raw_names": set()}
    findings["reached"] = set()
    ended = 0
    for number in range(walks):
        rng = random.Random(f"{seed}:{path}:{number}")
        random.seed(f"{seed}:{path}:{number}")  # the engine's own dice
        with contextlib.redirect_stdout(io.StringIO()):
            ended += bool(walk(content, rng, findings, turns))
    findings["unreached"] = steps_of(content) - findings["reached"]
    findings["ended"] = ended
    return findings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="+")
    parser.add_argument("--walks", type=int, default=25)
    parser.add_argument("--turns", type=int, default=150)
    parser.add_argument("--seed", default="walk")
    args = parser.parse_args(argv)

    failed = 0
    for path in args.files:
        try:
            found = walk_file(path, args.walks, args.turns, args.seed)
        except Exception as error:
            print(f"✗ {path}: could not be walked: {describe(error)}")
            failed += 1
            continue
        mark = "✗" if found["raised"] else "✓"
        print(
            f"{mark} {path}: {found['ended']}/{args.walks} walks reached its end, "
            f"{len(found['unreached'])} steps never reached"
        )
        for where, bucket, said, error in sorted(found["raised"]):
            print(f"    raised at {where} [{bucket}] answer {said!r}: {error}")
        for where, text in sorted(found["unrendered"])[:8]:
            print(f"    unrendered template at {where}: {text!r}")
        for where, name in sorted(found["raw_names"])[:8]:
            print(f"    raw name shown at {where}: {name} (say {{{{{name}}}}})")
        for section, step in sorted(found["unreached"])[:12]:
            print(f"    never reached: {section}:{step}")
        failed += bool(found["raised"])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
