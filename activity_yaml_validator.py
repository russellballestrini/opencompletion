#!/usr/bin/env python3
"""
Universal YAML Validator for Activity Configurations

This module provides comprehensive validation for activity YAML files,
particularly battleship configurations and other interactive activities.
It validates structure, syntax, Python code blocks, and logical consistency.
"""

import math
import yaml
import re
import sys
import argparse
from typing import Dict, List, Any, Tuple
from pathlib import Path

from activity_gallery import KINDS as GALLERY_KINDS

# Every key our engine reads, per level (activity_engine.py, activity.py).
# A key outside these is ignored at runtime, so a typo (`transitons`,
# `metadata_ad`) would pass silently: the validator warns on it.
KNOWN_KEYS = {
    "activity": {
        "sections",
        "default_max_attempts_per_step",
        "tokens_for_ai_rubric",
        "classifier_model",
        "feedback_model",
        "title",
        "description",
        "kind",
        "listed",
        "allow_clarifying_questions",
        "subject",
    },
    "section": {"section_id", "title", "steps"},
    "step": {
        "step_id",
        "title",
        "content_blocks",
        "question",
        "tokens_for_ai",
        "feedback_tokens_for_ai",
        "buckets",
        "transitions",
        "processing_script",
        "pre_script",
        "post_script",
        "hints",
        "random_buckets",
        "feedback_prompts",
        "classifier_model",
        "feedback_model",
        "next_section_and_step",
        "bucket_criteria",
        "required_elements",
        "allow_clarifying_questions",
        "question_type",
        "choices",
        "answer",
        "answer_mode",
        "mc_correct",
        "mc_incorrect",
        "mc_ai_feedback",
    },
    "transition": {
        "content_blocks",
        "ai_feedback",
        "next_section_and_step",
        "counts_as_attempt",
        "metadata_add",
        "metadata_tmp_add",
        "metadata_remove",
        "metadata_clear",
        "metadata_random",
        "metadata_tmp_random",
        "metadata_weighted_random",
        "metadata_tmp_weighted_random",
        "metadata_append",
        "metadata_tmp_append",
        "metadata_conditions",
        "metadata_feedback_filter",
        "run_processing_script",
        "run_post_script",
    },
}

# Multiple-choice steps (unyaml's question_type): graded by comparing the
# chosen option id(s) to `answer`, no model asked.
MULTIPLE_CHOICE_TYPES = ("multiple_choice", "multiple-choice", "mc")
ANSWER_MODES = ("one", "any", "all")
MC_DEFAULT_BUCKETS = ["correct", "incorrect"]


class ValidationError(Exception):
    """Custom exception for validation errors"""

    pass


def step_buckets(step):
    """A step's buckets: as listed, else a multiple-choice step's default."""
    if "buckets" in step:
        return step["buckets"] if isinstance(step["buckets"], list) else []
    if step.get("question_type") in MULTIPLE_CHOICE_TYPES:
        return list(MC_DEFAULT_BUCKETS)
    return []


class ActivityYAMLValidator:
    """
    Comprehensive validator for activity YAML configurations

    Validates:
    - YAML syntax and structure
    - Required fields and schema compliance
    - Python code blocks (processing_script, pre_script)
    - Logic flow and transitions
    - Battleship-specific rules
    - Token limits and AI prompt structures
    """

    def __init__(self):
        self.errors = []
        self.warnings = []
        self.current_file = None

        # Regex patterns for template validation
        # Jinja2 control structures (NOT ALLOWED)
        self.jinja2_control_pattern = re.compile(
            r"\{%\s*(if|for|elif|else|endif|endfor|block|endblock|macro|endmacro|set|include|extends)\s"
        )
        # Handlebars control structures (NOT ALLOWED)
        self.handlebars_control_pattern = re.compile(
            r"\{\{#(if|each|unless|with)|\{\{/(if|each|unless|with)\}\}|\{\{else\}\}"
        )
        # Valid substitution patterns (ALLOWED)
        self.valid_substitution_pattern = re.compile(
            r"\{\{[a-zA-Z_][a-zA-Z0-9_\.]*\}\}"
        )

    def _check_template_syntax(self, text: str, location: str):
        """
        Check text for invalid template control structures.

        OpenCompletion uses a substitution-only template system:
        - ALLOWED: {{variable}}, {{metadata.key}}, {{current_attempt}}
        - NOT ALLOWED: {% if %}, {{#if}}, loops, conditionals

        Args:
            text: The text content to check
            location: Human-readable location string for error messages
        """
        if not isinstance(text, str):
            return

        # Check for Jinja2 control structures
        jinja2_match = self.jinja2_control_pattern.search(text)
        if jinja2_match:
            self.errors.append(
                f"{location}: Jinja2 control structures ({{%% %}}) are NOT supported. "
                f"Found: '{jinja2_match.group(0)}...'. "
                f"Use 'show_if' conditions or pre-compute values in scripts instead."
            )

        # Check for Handlebars control structures
        handlebars_match = self.handlebars_control_pattern.search(text)
        if handlebars_match:
            self.errors.append(
                f"{location}: Handlebars control structures ({{{{#}}}}) are NOT supported. "
                f"Found: '{handlebars_match.group(0)}...'. "
                f"Use 'show_if' conditions or pre-compute values in scripts instead."
            )

    def validate_file(self, file_path: str) -> Tuple[bool, List[str], List[str]]:
        """
        Validate a YAML file and return results

        Returns:
            Tuple of (is_valid, errors, warnings)
        """
        self.errors = []
        self.warnings = []
        self.current_file = file_path

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            # Parse YAML
            try:
                data = yaml.safe_load(content)
            except yaml.YAMLError as e:
                self.errors.append(f"YAML syntax error: {e}")
                return False, self.errors, self.warnings

            # Validate structure
            self._validate_structure(data)
            if not isinstance(data, dict):
                return False, self.errors, self.warnings

            if not file_path.endswith("SPEC.yaml"):
                # SPEC.yaml holds examples at its root, not an activity's keys.
                self._validate_vocabulary(data)

            # Validate sections
            if "sections" in data:
                self._validate_sections(data["sections"])

            # Validate universal activity rules
            self._validate_activity_rules(data)

            # Validate Python code blocks
            self._validate_python_code(data)

            # Validate logic flow
            self._validate_logic_flow(data)

            return len(self.errors) == 0, self.errors, self.warnings

        except Exception as e:
            import traceback

            self.errors.append(f"Unexpected error: {e}")
            self.errors.append(f"Traceback: {traceback.format_exc()}")
            return False, self.errors, self.warnings

    def _validate_structure(self, data: Dict[str, Any]):
        """Validate basic YAML structure"""
        if not isinstance(data, dict):
            self.errors.append("Root level must be a dictionary")
            return

        # Check required top-level fields
        required_fields = ["sections"]
        for field in required_fields:
            if field not in data:
                self.errors.append(f"Missing required field: {field}")

        # Validate optional fields
        if "default_max_attempts_per_step" in data:
            if (
                not isinstance(data["default_max_attempts_per_step"], int)
                or data["default_max_attempts_per_step"] < 1
            ):
                self.errors.append(
                    "default_max_attempts_per_step must be a positive integer"
                )

        if "tokens_for_ai_rubric" in data:
            if not isinstance(data["tokens_for_ai_rubric"], str):
                self.errors.append("tokens_for_ai_rubric must be a string")

        if "classifier_model" in data:
            if not isinstance(data["classifier_model"], str):
                self.errors.append("classifier_model must be a string")

        if "feedback_model" in data:
            if not isinstance(data["feedback_model"], str):
                self.errors.append("feedback_model must be a string")

        # What our Activities gallery shows (activity_gallery.py): each is
        # optional & derived from the activity when left out.
        for field in ("title", "description", "kind"):
            if field in data and (
                not isinstance(data[field], str) or not data[field].strip()
            ):
                self.errors.append(f"{field} must be a non-empty string")
        if "allow_clarifying_questions" in data and not isinstance(
            data["allow_clarifying_questions"], bool
        ):
            self.errors.append("allow_clarifying_questions must be true or false")
        description = data.get("description")
        if isinstance(description, str) and len(description.strip()) > 140:
            self.warnings.append(
                f"description is {len(description.strip())} characters; our"
                " gallery cards show one line of 140 at most"
            )
        if "listed" in data and not isinstance(data["listed"], bool):
            self.errors.append("listed must be true or false")
        if isinstance(data.get("kind"), str) and data["kind"].strip():
            if data["kind"].strip().lower() not in GALLERY_KINDS:
                self.errors.append(
                    f"kind must be one of {', '.join(GALLERY_KINDS)}"
                    f" (got '{data['kind']}')"
                )

    def _validate_sections(self, sections: List[Dict[str, Any]]):
        """Validate sections structure"""
        if not isinstance(sections, list):
            self.errors.append("sections must be a list")
            return

        if not sections:
            self.errors.append("At least one section is required")
            return

        section_ids = set()
        for i, section in enumerate(sections):
            if not isinstance(section, dict):
                self.errors.append(f"Section {i} must be a dictionary")
                continue

            # Validate section structure
            self._validate_section(section, i)

            # Check for duplicate section IDs
            if "section_id" in section:
                if section["section_id"] in section_ids:
                    self.errors.append(f"Duplicate section_id: {section['section_id']}")
                section_ids.add(section["section_id"])

    def _validate_section(self, section: Dict[str, Any], section_index: int):
        """Validate individual section"""
        required_fields = ["section_id", "title", "steps"]
        for field in required_fields:
            if field not in section:
                self.errors.append(
                    f"Section {section_index}: Missing required field '{field}'"
                )

        if "steps" in section:
            self._validate_steps(
                section["steps"], section.get("section_id", f"section_{section_index}")
            )

    def _validate_steps(self, steps: List[Dict[str, Any]], section_id: str):
        """Validate steps within a section"""
        if not isinstance(steps, list):
            self.errors.append(f"Section {section_id}: steps must be a list")
            return

        if not steps:
            self.errors.append(f"Section {section_id}: At least one step is required")
            return

        step_ids = set()
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                self.errors.append(
                    f"Section {section_id}, step {i}: Must be a dictionary"
                )
                continue

            self._validate_step(step, section_id, i)

            # Check for duplicate step IDs
            if "step_id" in step:
                if step["step_id"] in step_ids:
                    self.errors.append(
                        f"Section {section_id}: Duplicate step_id '{step['step_id']}'"
                    )
                step_ids.add(step["step_id"])

    def _validate_step(self, step: Dict[str, Any], section_id: str, step_index: int):
        """Validate individual step"""
        step_id = step.get("step_id", f"step_{step_index}")

        # Required fields
        required_fields = ["step_id", "title"]
        for field in required_fields:
            if field not in step:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: Missing required field '{field}'"
                )

        # Validate optional model overrides at step level
        if "classifier_model" in step:
            if not isinstance(step["classifier_model"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: classifier_model must be a string"
                )

        if "feedback_model" in step:
            if not isinstance(step["feedback_model"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: feedback_model must be a string"
                )

        # Validate content_blocks or question
        has_content = "content_blocks" in step
        has_question = "question" in step

        if not has_content and not has_question:
            self.errors.append(
                f"Section {section_id}, step {step_id}: Must have either 'content_blocks' or 'question'"
            )

        if has_content:
            self._validate_content_blocks(step["content_blocks"], section_id, step_id)

        if has_question:
            self._validate_question_step(step, section_id, step_id)

        if "next_section_and_step" in step:
            where = f"Section {section_id}, step {step_id}"
            if has_question:
                self.warnings.append(
                    f"{where}: 'next_section_and_step' on a question step is ignored;"
                    " put it on each transition"
                )
            elif isinstance(step["next_section_and_step"], list):
                self._validate_conditional_navigation(
                    step["next_section_and_step"], "(step)", section_id, step_id
                )
            elif not (
                isinstance(step["next_section_and_step"], str)
                and ":" in step["next_section_and_step"]
            ):
                self.errors.append(
                    f"{where}: 'next_section_and_step' must be 'section_id:step_id'"
                    " or a conditional list"
                )

    def _validate_content_blocks(
        self, content_blocks: List[str], section_id: str, step_id: str
    ):
        """Validate content blocks (v2.0 supports conditional blocks)"""
        if not isinstance(content_blocks, list):
            self.errors.append(
                f"Section {section_id}, step {step_id}: content_blocks must be a list"
            )
            return

        for i, block in enumerate(content_blocks):
            if isinstance(block, str):
                # Simple string block - check for control structures
                self._check_template_syntax(
                    block, f"Section {section_id}, step {step_id}: content_blocks[{i}]"
                )
            elif isinstance(block, dict):
                # Conditional block (v2.0)
                if "text" not in block:
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: content_blocks[{i}] dict must have 'text' field"
                    )
                elif not isinstance(block["text"], str):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: content_blocks[{i}]['text'] must be a string"
                    )
                else:
                    # Check text for control structures
                    self._check_template_syntax(
                        block["text"],
                        f"Section {section_id}, step {step_id}: content_blocks[{i}]['text']",
                    )

                if "show_if" in block:
                    if not isinstance(block["show_if"], dict):
                        self.errors.append(
                            f"Section {section_id}, step {step_id}: content_blocks[{i}]['show_if'] must be a dict"
                        )
            else:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: content_blocks[{i}] must be a string or dict"
                )

    def _validate_question_step(
        self, step: Dict[str, Any], section_id: str, step_id: str
    ):
        """Validate question-type step"""
        if "question" in step:
            if not isinstance(step["question"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: 'question' must be a string"
                )
            else:
                # Check question for control structures
                self._check_template_syntax(
                    step["question"],
                    f"Section {section_id}, step {step_id}: 'question'",
                )

        # Validate AI tokens
        if "tokens_for_ai" in step:
            if not isinstance(step["tokens_for_ai"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: 'tokens_for_ai' must be a string"
                )
            else:
                # Check tokens_for_ai for control structures
                self._check_template_syntax(
                    step["tokens_for_ai"],
                    f"Section {section_id}, step {step_id}: 'tokens_for_ai'",
                )

        if "feedback_tokens_for_ai" in step:
            if not isinstance(step["feedback_tokens_for_ai"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: 'feedback_tokens_for_ai' must be a string"
                )
            else:
                # Check feedback_tokens_for_ai for control structures
                self._check_template_syntax(
                    step["feedback_tokens_for_ai"],
                    f"Section {section_id}, step {step_id}: 'feedback_tokens_for_ai'",
                )

        # Validate feedback_prompts (new multi-prompt system)
        if "feedback_prompts" in step:
            self._validate_feedback_prompts(
                step["feedback_prompts"], section_id, step_id
            )

        # Validate hints (v2.0 progressive hints)
        if "hints" in step:
            self._validate_hints(step["hints"], section_id, step_id)

        self._validate_grading(step, section_id, step_id)

        # Validate buckets and transitions
        if "buckets" in step:
            self._validate_buckets(step["buckets"], section_id, step_id)

        # Validate random_buckets (optional)
        if "random_buckets" in step:
            self._validate_random_buckets(
                step["random_buckets"], step.get("buckets", []), section_id, step_id
            )

        if "transitions" in step:
            self._validate_transitions(
                step["transitions"], step_buckets(step), section_id, step_id
            )

    def _validate_vocabulary(self, data: Dict[str, Any]):
        """Warn on a key our engine never reads (KNOWN_KEYS): a typo there
        is otherwise ignored without a word."""

        def check(node, level, where):
            if not isinstance(node, dict):
                return
            for key in node:
                if key not in KNOWN_KEYS[level]:
                    self.warnings.append(
                        f"{where}: unknown {level} key '{key}' (ignored by our engine)"
                    )

        check(data, "activity", "Activity")
        sections = data.get("sections")
        if not isinstance(sections, list):
            return
        for section in sections:
            if not isinstance(section, dict):
                continue
            section_id = section.get("section_id", "?")
            check(section, "section", f"Section {section_id}")
            steps = section.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, dict):
                    continue
                where = f"Section {section_id}, step {step.get('step_id', '?')}"
                check(step, "step", where)
                transitions = step.get("transitions")
                if isinstance(transitions, dict):
                    for bucket, transition in transitions.items():
                        check(transition, "transition", f"{where}, bucket {bucket}")

    def _validate_grading(self, step: Dict[str, Any], section_id: str, step_id: str):
        """bucket_criteria, required_elements, allow_clarifying_questions &
        multiple choice (unyaml's grading primitives)."""
        where = f"Section {section_id}, step {step_id}"
        buckets = step_buckets(step)

        if "allow_clarifying_questions" in step and not isinstance(
            step["allow_clarifying_questions"], bool
        ):
            self.errors.append(
                f"{where}: allow_clarifying_questions must be true or false"
            )

        criteria = step.get("bucket_criteria")
        if criteria is not None:
            if not isinstance(criteria, dict) or not criteria:
                self.errors.append(f"{where}: bucket_criteria must map buckets to text")
            else:
                for bucket, text in criteria.items():
                    if bucket not in buckets:
                        self.errors.append(
                            f"{where}: bucket_criteria names '{bucket}', not one of its buckets"
                        )
                    if not isinstance(text, str) or not text.strip():
                        self.errors.append(
                            f"{where}: bucket_criteria['{bucket}'] must be non-empty text"
                        )

        elements = step.get("required_elements")
        if elements is not None:
            if (
                not isinstance(elements, list)
                or not elements
                or not all(isinstance(e, str) and e.strip() for e in elements)
            ):
                self.errors.append(
                    f"{where}: required_elements must be a list of non-empty text"
                )
            elif len(elements) > 8:
                # unyaml's limit: past 8 a grader stops checking each one.
                self.warnings.append(
                    f"{where}: required_elements lists {len(elements)}; keep it to"
                    " 8 or fewer checkable elements"
                )

        if "question_type" not in step:
            for key in (
                "choices",
                "answer",
                "answer_mode",
                "mc_correct",
                "mc_incorrect",
            ):
                if key in step:
                    self.warnings.append(
                        f"{where}: '{key}' is read only on a multiple-choice step"
                        " (question_type: multiple_choice)"
                    )
            return

        if step["question_type"] not in MULTIPLE_CHOICE_TYPES:
            self.errors.append(
                f"{where}: question_type must be one of {', '.join(MULTIPLE_CHOICE_TYPES)}"
            )
            return
        choices = step.get("choices")
        ids = []
        if not isinstance(choices, list) or len(choices) < 2:
            self.errors.append(f"{where}: a multiple-choice step needs 2+ choices")
        else:
            for i, choice in enumerate(choices):
                if not (
                    isinstance(choice, dict)
                    and isinstance(choice.get("id"), (str, int))
                    and not isinstance(choice.get("id"), bool)
                    and isinstance(choice.get("text"), str)
                    and choice["text"].strip()
                ):
                    self.errors.append(f"{where}: choices[{i}] must be {{id, text}}")
                    continue
                ids.append(str(choice["id"]))
            if len(set(ids)) != len(ids):
                self.errors.append(f"{where}: choice ids must be unique")
        answer = step.get("answer")
        answers = answer if isinstance(answer, list) else [answer]
        if answer is None or answer == []:
            self.errors.append(f"{where}: a multiple-choice step needs an answer")
        elif ids:
            for one in answers:
                if str(one) not in ids:
                    self.errors.append(f"{where}: answer '{one}' is not a choice id")
        mode = step.get("answer_mode")
        if mode is not None:
            if mode not in ANSWER_MODES:
                self.errors.append(
                    f"{where}: answer_mode must be one of {', '.join(ANSWER_MODES)}"
                )
            elif mode == "one" and isinstance(answer, list) and len(answer) > 1:
                self.errors.append(
                    f"{where}: answer_mode 'one' takes one answer; use 'any' or 'all'"
                )
        for key in ("mc_correct", "mc_incorrect"):
            if key in step and step[key] not in buckets:
                self.errors.append(
                    f"{where}: {key} '{step[key]}' is not one of its buckets"
                )
        if "mc_ai_feedback" in step and not isinstance(step["mc_ai_feedback"], bool):
            self.errors.append(f"{where}: mc_ai_feedback must be true or false")
        if "transitions" not in step:
            self.errors.append(f"{where}: a multiple-choice step needs transitions")

    def _validate_feedback_prompts(
        self, feedback_prompts: List[Dict[str, Any]], section_id: str, step_id: str
    ):
        """Validate feedback_prompts structure"""
        if not isinstance(feedback_prompts, list):
            self.errors.append(
                f"Section {section_id}, step {step_id}: 'feedback_prompts' must be a list"
            )
            return

        if len(feedback_prompts) == 0:
            self.errors.append(
                f"Section {section_id}, step {step_id}: 'feedback_prompts' cannot be empty"
            )
            return

        prompt_names = set()
        for i, prompt in enumerate(feedback_prompts):
            if not isinstance(prompt, dict):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: feedback_prompts[{i}] must be a dictionary"
                )
                continue

            # Required fields for each prompt
            required_fields = ["name", "tokens_for_ai"]
            for field in required_fields:
                if field not in prompt:
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: feedback_prompts[{i}] missing required field '{field}'"
                    )

            # Validate name uniqueness
            if "name" in prompt:
                if not isinstance(prompt["name"], str):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: feedback_prompts[{i}].name must be a string"
                    )
                else:
                    if prompt["name"] in prompt_names:
                        self.errors.append(
                            f"Section {section_id}, step {step_id}: duplicate feedback prompt name '{prompt['name']}'"
                        )
                    prompt_names.add(prompt["name"])

            # Validate tokens_for_ai
            if "tokens_for_ai" in prompt:
                if not isinstance(prompt["tokens_for_ai"], str):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: feedback_prompts[{i}].tokens_for_ai must be a string"
                    )
                else:
                    # Check for control structures
                    self._check_template_syntax(
                        prompt["tokens_for_ai"],
                        f"Section {section_id}, step {step_id}: feedback_prompts[{i}].tokens_for_ai",
                    )
                    # Check for STFU token usage (informational)
                    if "STFU" in prompt["tokens_for_ai"]:
                        # This is valid - STFU token is used to suppress empty feedback messages
                        pass

            # Validate metadata_filter (optional)
            if "metadata_filter" in prompt:
                if not isinstance(prompt["metadata_filter"], list):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: feedback_prompts[{i}].metadata_filter must be a list"
                    )
                else:
                    for j, filter_key in enumerate(prompt["metadata_filter"]):
                        if not isinstance(filter_key, str):
                            self.errors.append(
                                f"Section {section_id}, step {step_id}: feedback_prompts[{i}].metadata_filter[{j}] must be a string"
                            )

    def _validate_buckets(self, buckets: List[str], section_id: str, step_id: str):
        """Validate buckets list"""
        if not isinstance(buckets, list):
            self.errors.append(
                f"Section {section_id}, step {step_id}: 'buckets' must be a list"
            )
            return

        if not buckets:
            self.warnings.append(
                f"Section {section_id}, step {step_id}: Empty buckets list"
            )
            return

        for i, bucket in enumerate(buckets):
            if isinstance(bucket, bool):
                self.warnings.append(
                    f"Section {section_id}, step {step_id}: buckets[{i}] is {bucket}:"
                    " YAML reads a bare yes/no/on/off as true/false; quote it"
                )
            if not isinstance(bucket, (str, int, bool)):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: buckets[{i}] must be a string, integer, or boolean"
                )

    def _validate_random_buckets(
        self,
        random_buckets: Dict[str, Any],
        buckets: List[str],
        section_id: str,
        step_id: str,
    ):
        """Validate random_buckets configuration"""
        if not isinstance(random_buckets, dict):
            self.errors.append(
                f"Section {section_id}, step {step_id}: 'random_buckets' must be a dictionary"
            )
            return

        # Each key should be a bucket name that exists in the buckets list
        for bucket_name, config in random_buckets.items():
            # Check if bucket exists in buckets list
            if bucket_name not in buckets:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: random_buckets key '{bucket_name}' not found in buckets list"
                )
                continue

            # Validate config structure
            if not isinstance(config, dict):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: random_buckets['{bucket_name}'] must be a dictionary"
                )
                continue

            # Validate probability field
            if "probability" not in config:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: random_buckets['{bucket_name}'] missing required field 'probability'"
                )
            else:
                prob = config["probability"]
                if not isinstance(prob, (int, float)):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: random_buckets['{bucket_name}'].probability must be a number"
                    )
                elif prob < 0 or prob > 1:
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: random_buckets['{bucket_name}'].probability must be between 0 and 1 (got {prob})"
                    )

        # Check total probability (warning if > 1.0, since they can overlap)
        total_prob = sum(
            config.get("probability", 0)
            for config in random_buckets.values()
            if isinstance(config, dict)
            and isinstance(config.get("probability"), (int, float))
        )
        if total_prob > 1.0:
            self.warnings.append(
                f"Section {section_id}, step {step_id}: Total probability of random_buckets is {total_prob:.2f} (>1.0). "
                "This means multiple events can trigger simultaneously (overlapping)."
            )

    def _validate_transitions(
        self,
        transitions: Dict[str, Any],
        buckets: List[Any],
        section_id: str,
        step_id: str,
    ):
        """Validate transitions dictionary"""
        if not isinstance(transitions, dict):
            self.errors.append(
                f"Section {section_id}, step {step_id}: 'transitions' must be a dictionary"
            )
            return

        # Check that all buckets have corresponding transitions
        for bucket in buckets:
            if bucket not in transitions:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: Missing transition for bucket '{bucket}'"
                )

        # Check for unused transitions
        for transition_key in transitions:
            if transition_key not in buckets:
                self.warnings.append(
                    f"Section {section_id}, step {step_id}: Unused transition '{transition_key}'"
                )

        # Validate each transition
        for bucket, transition in transitions.items():
            self._validate_transition(transition, bucket, section_id, step_id)

    def _validate_transition(
        self, transition: Dict[str, Any], bucket: str, section_id: str, step_id: str
    ):
        """Validate individual transition"""
        if not isinstance(transition, dict):
            self.errors.append(
                f"Section {section_id}, step {step_id}, bucket {bucket}: Transition must be a dictionary"
            )
            return

        # Validate next_section_and_step format (v2.0 supports conditional navigation)
        if "next_section_and_step" in transition:
            next_step = transition["next_section_and_step"]
            if isinstance(next_step, str):
                # Simple string navigation
                if ":" not in next_step:
                    self.errors.append(
                        f"Section {section_id}, step {step_id}, bucket {bucket}: 'next_section_and_step' must be in format 'section_id:step_id'"
                    )
            elif isinstance(next_step, list):
                # Conditional navigation (v2.0)
                self._validate_conditional_navigation(
                    next_step, bucket, section_id, step_id
                )
            else:
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: 'next_section_and_step' must be a string or list"
                )

        # Validate metadata operations
        metadata_fields = [
            "metadata_add",
            "metadata_tmp_add",
            "metadata_append",
            "metadata_tmp_append",
            "metadata_random",
            "metadata_tmp_random",
            "metadata_remove",
            "metadata_clear",
            "metadata_feedback_filter",
            "metadata_conditions",
            "metadata_weighted_random",  # v2.0
            "metadata_tmp_weighted_random",  # v2.0
        ]
        for field in metadata_fields:
            if field in transition:
                if field == "metadata_clear":
                    if not isinstance(transition[field], bool):
                        self.errors.append(
                            f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' must be boolean"
                        )
                elif field == "metadata_feedback_filter":
                    if not isinstance(transition[field], list):
                        self.errors.append(
                            f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' must be a list"
                        )
                    else:
                        for item in transition[field]:
                            if not isinstance(item, str):
                                self.errors.append(
                                    f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' items must be strings"
                                )
                elif field == "metadata_remove":
                    if isinstance(transition[field], str):
                        # Single key to remove
                        pass
                    elif isinstance(transition[field], list):
                        # List of keys to remove
                        for item in transition[field]:
                            if not isinstance(item, str):
                                self.errors.append(
                                    f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' list items must be strings"
                                )
                    else:
                        self.errors.append(
                            f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' must be a string or list of strings"
                        )
                elif field in (
                    "metadata_weighted_random",
                    "metadata_tmp_weighted_random",
                ):
                    self._validate_weighted_random(
                        transition[field], field, bucket, section_id, step_id
                    )
                elif field in ("metadata_random", "metadata_tmp_random"):
                    if not isinstance(transition[field], dict):
                        self.errors.append(
                            f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' must be a dictionary"
                        )
                    elif not transition[field]:
                        self.errors.append(
                            f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' must not be empty"
                        )
                else:
                    if not isinstance(transition[field], dict):
                        self.errors.append(
                            f"Section {section_id}, step {step_id}, bucket {bucket}: '{field}' must be a dictionary"
                        )

        # Validate other transition fields
        for bool_flag in (
            "run_processing_script",
            "run_post_script",
            "counts_as_attempt",
        ):
            if bool_flag in transition:
                if not isinstance(transition[bool_flag], bool):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}, bucket {bucket}: '{bool_flag}' must be boolean"
                    )

        if "ai_feedback" in transition:
            ai_feedback = transition["ai_feedback"]
            if not isinstance(ai_feedback, dict):
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: 'ai_feedback' must be a dictionary"
                )
            elif "tokens_for_ai" in ai_feedback:
                if not isinstance(ai_feedback["tokens_for_ai"], str):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}, bucket {bucket}: ai_feedback.tokens_for_ai must be a string"
                    )
                else:
                    # Check ai_feedback tokens for control structures
                    self._check_template_syntax(
                        ai_feedback["tokens_for_ai"],
                        f"Section {section_id}, step {step_id}, bucket {bucket}: ai_feedback.tokens_for_ai",
                    )

        if "content_blocks" in transition:
            if not isinstance(transition["content_blocks"], list):
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: 'content_blocks' must be a list"
                )
            else:
                # v2.0: content_blocks can be strings or dicts with text/show_if
                self._validate_content_blocks(
                    transition["content_blocks"], section_id, f"{step_id}:{bucket}"
                )

    def _validate_weighted_random(
        self,
        mapping: Any,
        field: str,
        bucket: str,
        section_id: str,
        step_id: str,
    ):
        """Validate metadata_weighted_random / metadata_tmp_weighted_random."""
        prefix = f"Section {section_id}, step {step_id}, bucket {bucket}"
        if not isinstance(mapping, dict):
            self.errors.append(f"{prefix}: '{field}' must be a dictionary")
            return
        for key, options in mapping.items():
            if not isinstance(options, list) or not options:
                self.errors.append(
                    f"{prefix}: '{field}.{key}' must be a non-empty list of {{value, weight}} entries"
                )
                continue
            total_weight = 0.0
            all_weights_valid = True
            for i, entry in enumerate(options):
                if not isinstance(entry, dict):
                    self.errors.append(
                        f"{prefix}: '{field}.{key}[{i}]' must be a dictionary with 'value' and 'weight'"
                    )
                    all_weights_valid = False
                    continue
                if "value" not in entry:
                    self.errors.append(
                        f"{prefix}: '{field}.{key}[{i}]' missing required field 'value'"
                    )
                if "weight" not in entry:
                    self.errors.append(
                        f"{prefix}: '{field}.{key}[{i}]' missing required field 'weight'"
                    )
                    all_weights_valid = False
                    continue
                weight = entry["weight"]
                if (
                    isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                    or not math.isfinite(weight)
                    or weight < 0
                ):
                    self.errors.append(
                        f"{prefix}: '{field}.{key}[{i}].weight' must be a non-negative number"
                    )
                    all_weights_valid = False
                else:
                    total_weight += weight
            if all_weights_valid and total_weight <= 0:
                self.errors.append(
                    f"{prefix}: '{field}.{key}' weights must sum to a positive number"
                )

    def _validate_hints(
        self, hints: List[Dict[str, Any]], section_id: str, step_id: str
    ):
        """Validate progressive hints system (v2.0)"""
        if not isinstance(hints, list):
            self.errors.append(
                f"Section {section_id}, step {step_id}: 'hints' must be a list"
            )
            return

        if not hints:
            self.warnings.append(
                f"Section {section_id}, step {step_id}: Empty hints list"
            )
            return

        for i, hint in enumerate(hints):
            if not isinstance(hint, dict):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: hints[{i}] must be a dictionary"
                )
                continue

            # Validate required fields
            if "attempt" not in hint:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: hints[{i}] missing required field 'attempt'"
                )
            elif not isinstance(hint["attempt"], int) or hint["attempt"] < 1:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: hints[{i}]['attempt'] must be a positive integer"
                )

            if "text" not in hint:
                self.errors.append(
                    f"Section {section_id}, step {step_id}: hints[{i}] missing required field 'text'"
                )
            elif not isinstance(hint["text"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: hints[{i}]['text'] must be a string"
                )
            else:
                # Check hint text for control structures
                self._check_template_syntax(
                    hint["text"],
                    f"Section {section_id}, step {step_id}: hints[{i}]['text']",
                )

            # Validate optional fields
            if "counts_as_attempt" in hint and not isinstance(
                hint["counts_as_attempt"], bool
            ):
                self.errors.append(
                    f"Section {section_id}, step {step_id}: hints[{i}]['counts_as_attempt'] must be a boolean"
                )

    def _validate_conditional_navigation(
        self, nav_list: List[Dict[str, Any]], bucket: str, section_id: str, step_id: str
    ):
        """Validate conditional navigation structure (v2.0)"""
        if not isinstance(nav_list, list):
            self.errors.append(
                f"Section {section_id}, step {step_id}, bucket {bucket}: conditional navigation must be a list"
            )
            return

        has_else = False
        for i, branch in enumerate(nav_list):
            if not isinstance(branch, dict):
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}] must be a dictionary"
                )
                continue

            # Check for if/elif/else
            if "if" in branch:
                if not isinstance(branch["if"], dict):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}]['if'] must be a dict"
                    )
            elif "elif" in branch:
                if not isinstance(branch["elif"], dict):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}]['elif'] must be a dict"
                    )
            elif "else" in branch:
                has_else = True
                # else doesn't need conditions
            else:
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}] must have 'if', 'elif', or 'else'"
                )

            # Check for goto
            if "goto" not in branch:
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}] missing required field 'goto'"
                )
            elif not isinstance(branch["goto"], str):
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}]['goto'] must be a string"
                )
            elif ":" not in branch["goto"]:
                self.errors.append(
                    f"Section {section_id}, step {step_id}, bucket {bucket}: navigation[{i}]['goto'] must be in format 'section_id:step_id'"
                )

        if not has_else:
            self.warnings.append(
                f"Section {section_id}, step {step_id}, bucket {bucket}: conditional navigation has no 'else' clause - may not always resolve"
            )

    def _validate_python_code(self, data: Dict[str, Any]):
        """Validate Python code blocks in scripts"""

        def validate_code_block(code: str, location: str):
            if not code or not isinstance(code, str):
                return

            try:
                # Compile, never run: a script is exec'd as a module's top
                # level, where ast.parse alone lets a `return` through.
                compile(code, location, "exec")
            except SyntaxError as e:
                self.errors.append(f"{location}: Python syntax error - {e}")
            except Exception as e:
                self.errors.append(f"{location}: Python parsing error - {e}")

            # Check for common issues
            self._check_python_code_quality(code, location)

        # Recursively find and validate all Python code blocks
        self._find_and_validate_scripts(data, validate_code_block)

    def _find_and_validate_scripts(self, obj: Any, validator, path: str = "root"):
        """Recursively find and validate Python scripts"""
        if isinstance(obj, dict):
            for key, value in obj.items():
                current_path = f"{path}.{key}"
                if key in (
                    "processing_script",
                    "pre_script",
                    "post_script",
                ) and isinstance(value, str):
                    validator(value, current_path)
                else:
                    self._find_and_validate_scripts(value, validator, current_path)
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                self._find_and_validate_scripts(item, validator, f"{path}[{i}]")

    def _check_python_code_quality(self, code: str, location: str):
        """Check Python code for common issues and best practices"""
        lines = code.split("\n")

        # Check for empty except blocks
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("except"):
                # Look for the next non-empty line
                next_line_idx = i + 1
                while next_line_idx < len(lines) and not lines[next_line_idx].strip():
                    next_line_idx += 1

                if next_line_idx < len(lines):
                    next_line = lines[next_line_idx].strip()
                    if next_line == "pass":
                        self.warnings.append(
                            f"{location} line {i+1}: Empty except block with only 'pass'"
                        )

        # Check for potential security issues
        dangerous_patterns = [
            ("exec(", "Use of exec() can be dangerous"),
            ("eval(", "Use of eval() can be dangerous"),
            ("__import__(", "Dynamic imports should be used carefully"),
        ]

        for pattern, message in dangerous_patterns:
            if pattern in code:
                self.warnings.append(f"{location}: {message}")

    def _validate_activity_rules(self, data: Dict[str, Any]):
        """Validate universal activity rules"""
        if not isinstance(data, dict):
            return
        sections = data.get("sections")
        if not isinstance(sections, list):
            return

        # Find truly terminal steps (last step of last section with no transitions)
        for section_idx, section in enumerate(sections):
            if not isinstance(section, dict):
                continue
            steps = section.get("steps")
            if not isinstance(steps, list) or not steps:
                continue

            # Check if this is the last section
            is_last_section = section_idx == len(sections) - 1

            for step_idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                step_id = step.get("step_id", "unknown")
                section_id = section.get("section_id", "unknown")

                # Check if this is the last step in the section
                is_last_step_in_section = step_idx == len(steps) - 1

                # A step is truly terminal only if:
                # 1. It's the last step of the last section AND has no transitions with next_section_and_step
                # OR
                # 2. All its transitions explicitly end the activity (no next_section_and_step anywhere)
                is_terminal = False

                transitions = step.get("transitions")
                if isinstance(transitions, dict):
                    # Check if any transition continues the flow
                    has_continuing_transition = False
                    for transition in transitions.values():
                        if (
                            isinstance(transition, dict)
                            and "next_section_and_step" in transition
                        ):
                            # v2.0: next_section_and_step can be string or list (conditional)
                            next_step_value = transition["next_section_and_step"]
                            if next_step_value:  # Not None or empty
                                has_continuing_transition = True
                                break

                    # If this is the last step of the last section and has no continuing transitions
                    if (
                        is_last_section
                        and is_last_step_in_section
                        and not has_continuing_transition
                    ):
                        is_terminal = True
                elif (
                    "transitions" not in step
                    and is_last_section
                    and is_last_step_in_section
                ):
                    # No transitions at all and it's the last step of the last section
                    is_terminal = True

                # Only validate true terminal steps
                if is_terminal:
                    if "question" in step:
                        self.errors.append(
                            f"Section {section_id}, step {step_id}: Final/terminal steps cannot have questions"
                        )

                    if "buckets" in step and step["buckets"]:
                        self.errors.append(
                            f"Section {section_id}, step {step_id}: Final/terminal steps should not have buckets"
                        )

        # Validate metadata_feedback_filter usage
        self._validate_metadata_filters(data)

        # Validate pre_script / post_script usage
        self._validate_pre_scripts(data)

    def _validate_metadata_filters(self, data: Dict[str, Any]):
        """Validate metadata_feedback_filter usage"""
        if not isinstance(data, dict):
            return
        sections = data.get("sections")
        if not isinstance(sections, list):
            return

        for section in sections:
            if not isinstance(section, dict):
                continue
            steps = section.get("steps")
            if not isinstance(steps, list):
                continue

            section_id = section.get("section_id", "unknown")
            for step in steps:
                if not isinstance(step, dict):
                    continue
                step_id = step.get("step_id", "unknown")
                transitions = step.get("transitions")
                if not isinstance(transitions, dict):
                    continue

                for bucket, transition in transitions.items():
                    if (
                        isinstance(transition, dict)
                        and "metadata_feedback_filter" in transition
                    ):
                        # Check if step has feedback_tokens_for_ai or feedback_prompts
                        if (
                            "feedback_tokens_for_ai" not in step
                            and "feedback_prompts" not in step
                        ):
                            self.warnings.append(
                                f"Section {section_id}, step {step_id}: metadata_feedback_filter used but no feedback_tokens_for_ai or feedback_prompts defined"
                            )

    def _validate_pre_scripts(self, data: Dict[str, Any]):
        """Validate pre_script and post_script usage"""
        if not isinstance(data, dict):
            return
        sections = data.get("sections")
        if not isinstance(sections, list):
            return

        for section in sections:
            if not isinstance(section, dict):
                continue
            steps = section.get("steps")
            if not isinstance(steps, list):
                continue

            section_id = section.get("section_id", "unknown")
            for step in steps:
                if not isinstance(step, dict):
                    continue
                step_id = step.get("step_id", "unknown")

                if "pre_script" in step:
                    # Check if step has a question (pre_script should be used with questions)
                    if "question" not in step:
                        self.warnings.append(
                            f"Section {section_id}, step {step_id}: pre_script typically used with question steps"
                        )

                    # Validate pre_script is a string
                    if not isinstance(step["pre_script"], str):
                        self.errors.append(
                            f"Section {section_id}, step {step_id}: pre_script must be a string"
                        )

                if "post_script" in step and not isinstance(step["post_script"], str):
                    self.errors.append(
                        f"Section {section_id}, step {step_id}: post_script must be a string"
                    )

    def _validate_logic_flow(self, data: Dict[str, Any]):
        """Validate logical flow and transitions between steps"""
        if not isinstance(data, dict):
            return
        sections = data.get("sections")
        if not isinstance(sections, list):
            return

        # Build a map of all available steps and their sequential order
        all_steps = {}
        ordered_keys = []
        for section in sections:
            if not isinstance(section, dict):
                continue
            section_id = section.get("section_id")
            steps = section.get("steps")
            if not section_id or not isinstance(steps, list):
                continue

            for step in steps:
                if not isinstance(step, dict):
                    continue
                step_id = step.get("step_id")
                if step_id:
                    key = f"{section_id}:{step_id}"
                    all_steps[key] = step
                    ordered_keys.append(key)

        # Validate all transition targets
        for section in sections:
            if not isinstance(section, dict):
                continue
            section_id = section.get("section_id")
            steps = section.get("steps")
            if not section_id or not isinstance(steps, list):
                continue

            for step in steps:
                if not isinstance(step, dict):
                    continue
                step_id = step.get("step_id")
                own = step.get("next_section_and_step")
                if step_id and "question" not in step and own:
                    if isinstance(own, str):
                        targets = [own]
                    elif isinstance(own, list):
                        targets = [b.get("goto") for b in own if isinstance(b, dict)]
                    else:
                        targets = []
                    for target in targets:
                        if target and target not in all_steps:
                            self.errors.append(
                                f"Section {section_id}, step {step_id}: Invalid next_section_and_step '{target}'"
                            )
                transitions = step.get("transitions")
                if not step_id or not isinstance(transitions, dict):
                    continue

                for bucket, transition in transitions.items():
                    if (
                        isinstance(transition, dict)
                        and "next_section_and_step" in transition
                    ):
                        target = transition["next_section_and_step"]

                        # v2.0: target can be string or list (conditional navigation)
                        if isinstance(target, str):
                            if target not in all_steps:
                                self.errors.append(
                                    f"Section {section_id}, step {step_id}: Invalid transition target '{target}'"
                                )
                        elif isinstance(target, list):
                            # Conditional navigation - check all goto targets
                            for branch in target:
                                if isinstance(branch, dict) and "goto" in branch:
                                    goto_target = branch["goto"]
                                    if goto_target not in all_steps:
                                        self.errors.append(
                                            f"Section {section_id}, step {step_id}: Invalid conditional navigation target '{goto_target}'"
                                        )

        # Detect cycles among content-only steps (which have no question to
        # pause on, so show_until_question would loop forever).
        sequential_next = {
            ordered_keys[i]: ordered_keys[i + 1] for i in range(len(ordered_keys) - 1)
        }
        content_edges = {}
        for key, step in all_steps.items():
            if "question" in step:
                continue
            own = step.get("next_section_and_step")
            targets = []
            if isinstance(own, str) and own:
                if own in all_steps:
                    targets.append(own)
            elif isinstance(own, list):
                has_else = False
                for branch in own:
                    if not isinstance(branch, dict):
                        continue
                    if "else" in branch:
                        has_else = True
                    goto = branch.get("goto")
                    if isinstance(goto, str) and goto in all_steps:
                        targets.append(goto)
                if not has_else and key in sequential_next:
                    targets.append(sequential_next[key])
            elif key in sequential_next:
                targets.append(sequential_next[key])
            content_edges[key] = [
                t for t in targets if t in all_steps and "question" not in all_steps[t]
            ]

        # 0 = unvisited, 1 = on current DFS path, 2 = finished
        color = {}
        path = []
        reported = set()

        def dfs(node):
            color[node] = 1
            path.append(node)
            for nxt in content_edges.get(node, ()):
                state = color.get(nxt, 0)
                if state == 1:
                    cycle = path[path.index(nxt) :] + [nxt]
                    sig = tuple(sorted(cycle[:-1]))
                    if sig not in reported:
                        reported.add(sig)
                        self.errors.append(
                            f"Content-only step cycle detected: {' -> '.join(cycle)}"
                        )
                elif state == 0:
                    dfs(nxt)
            path.pop()
            color[node] = 2

        for node in content_edges:
            if color.get(node, 0) == 0:
                dfs(node)


def main():
    """Command line interface for the validator"""
    parser = argparse.ArgumentParser(description="Validate activity YAML files")
    parser.add_argument("files", nargs="+", help="YAML files to validate")
    parser.add_argument(
        "--strict", action="store_true", help="Treat warnings as errors"
    )
    parser.add_argument("--quiet", action="store_true", help="Only show errors")

    args = parser.parse_args()

    validator = ActivityYAMLValidator()
    total_errors = 0
    total_warnings = 0

    for file_path in args.files:
        if not Path(file_path).exists():
            print(f"❌ File not found: {file_path}")
            total_errors += 1
            continue

        if not args.quiet:
            print(f"\n📄 Validating: {file_path}")
            print("=" * 50)

        is_valid, errors, warnings = validator.validate_file(file_path)

        if errors:
            print(f"❌ {len(errors)} error(s):")
            for error in errors:
                print(f"   • {error}")
            total_errors += len(errors)

        if warnings and not args.quiet:
            print(f"⚠️  {len(warnings)} warning(s):")
            for warning in warnings:
                print(f"   • {warning}")
            total_warnings += len(warnings)

        if is_valid and not warnings:
            print(f"✅ {file_path} is valid!")
        elif is_valid:
            print(f"✅ {file_path} is valid (with warnings)")
        else:
            print(f"❌ {file_path} has errors")

    # Summary
    if not args.quiet:
        print(f"\n📊 Summary:")
        print(f"   Files checked: {len(args.files)}")
        print(f"   Errors: {total_errors}")
        print(f"   Warnings: {total_warnings}")

    # Exit code
    exit_code = 0
    if total_errors > 0:
        exit_code = 1
    elif args.strict and total_warnings > 0:
        exit_code = 1

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
