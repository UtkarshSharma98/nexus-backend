"""AI-First Practice Hub MCQ Generation Engine backed by Google Gemini."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import re
from typing import Any, Literal

from google.genai import types as genai_types
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.clients import get_gemini_client
from app.core.config import get_settings
from app.services.cms_service import (
    CMSValidationError,
    CMSWorkflowError,
    _clean_multiline,
    _clean_optional_text,
    _clean_text,
)

logger = logging.getLogger("uv_edtech.ai_question_generator")

DifficultyLevel = Literal["easy", "medium", "hard"]
OptionKey = Literal["A", "B", "C", "D"]
_VALID_OPTION_KEYS: tuple[OptionKey, ...] = ("A", "B", "C", "D")

_AMBIGUOUS_OPTION_PATTERNS = re.compile(
    r"\b("
    r"all\s+of\s+the\s+above|"
    r"none\s+of\s+the\s+above|"
    r"both\s+\(?[a-d]\)?\s+(?:and|&)\s+\(?[a-d]\)?|"
    r"more\s+than\s+one\s+of\s+the\s+above|"
    r"(?:options?\s+)?[a-d]\s*(?:,|/|and|&)\s*[a-d]\s*(?:are\s+)?(?:both|all)"
    r")\b",
    re.IGNORECASE,
)
_URL_FRAGMENT_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


class AIConfigurationError(CMSWorkflowError):
    """Raised when server-side Gemini credentials are missing or invalid."""

    def __init__(self, message: str = "Gemini AI is not configured on the server.") -> None:
        super().__init__(message, code="AI_NOT_CONFIGURED")


class AIRateLimitError(CMSWorkflowError):
    """Raised when an administrator exceeds controlled AI generation rate limits."""

    def __init__(self, message: str = "AI generation rate limit exceeded. Please wait before retrying.") -> None:
        super().__init__(message, code="AI_RATE_LIMIT_EXCEEDED")


class AIProviderError(CMSWorkflowError):
    """Raised when the upstream Gemini API fails or returns unusable output."""

    def __init__(self, message: str = "AI provider failed to generate valid questions.") -> None:
        super().__init__(message, code="AI_PROVIDER_ERROR")


def normalize_stem_text(stem: str) -> str:
    """Normalize a question stem for exact and near-duplicate comparison."""
    cleaned = re.sub(r"[^a-z0-9]+", " ", (stem or "").lower()).strip()
    return re.sub(r"\s+", " ", cleaned)


def stem_sha256(stem: str) -> str:
    """Return deterministic SHA-256 digest of a normalized question stem."""
    return hashlib.sha256(normalize_stem_text(stem).encode("utf-8")).hexdigest()


def is_near_duplicate_stem(candidate_stem: str, existing_norms: list[str]) -> bool:
    """Return True if candidate matches an existing normalized stem or has >= 85% token Jaccard overlap."""
    cand_norm = normalize_stem_text(candidate_stem)
    if not cand_norm:
        return True
    for existing in existing_norms:
        if not existing:
            continue
        if cand_norm == existing:
            return True
        cand_tokens = set(cand_norm.split())
        exist_tokens = set(existing.split())
        if len(cand_tokens) >= 5 and len(exist_tokens) >= 5:
            union = cand_tokens | exist_tokens
            if union and (len(cand_tokens & exist_tokens) / len(union)) >= 0.85:
                return True
    return False


class GeneratedOptionSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: OptionKey
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def _clean_option(cls, value: str) -> str:
        cleaned = _clean_multiline(value)
        if not cleaned:
            raise ValueError("Option text cannot be empty.")
        if _AMBIGUOUS_OPTION_PATTERNS.search(cleaned):
            raise ValueError(
                f"Option '{cleaned}' uses ambiguous multi-choice phrasing (all/none/both)."
            )
        return cleaned


class GeneratedMCQSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stem: str = Field(min_length=10, max_length=2000)
    options: list[GeneratedOptionSchema] = Field(min_length=4, max_length=4)
    correct_option: OptionKey
    explanation: str = Field(min_length=15, max_length=3000)
    distractor_rationales: dict[str, str] = Field(default_factory=dict)
    difficulty: DifficultyLevel
    source_reference: str | None = Field(default=None, max_length=500)
    tags: list[str] = Field(default_factory=list)

    @field_validator("stem", "explanation")
    @classmethod
    def _clean_required_text(cls, value: str) -> str:
        cleaned = _clean_multiline(value)
        if len(cleaned) < 10:
            raise ValueError("Question stem and explanation cannot be empty or trivial.")
        return cleaned

    @field_validator("options")
    @classmethod
    def _validate_distinct_options(
        cls, value: list[GeneratedOptionSchema]
    ) -> list[GeneratedOptionSchema]:
        by_key: dict[OptionKey, GeneratedOptionSchema] = {}
        norm_texts: set[str] = set()
        for opt in value:
            if opt.key in by_key:
                raise ValueError(f"Duplicate option key '{opt.key}'.")
            norm = normalize_stem_text(opt.text)
            if norm in norm_texts:
                raise ValueError("All four MCQ options must have distinct answers.")
            norm_texts.add(norm)
            by_key[opt.key] = opt
        if set(by_key.keys()) != set(_VALID_OPTION_KEYS):
            raise ValueError("MCQ must provide exactly options A, B, C, and D.")
        return [by_key[k] for k in _VALID_OPTION_KEYS]

    @field_validator("distractor_rationales")
    @classmethod
    def _clean_rationales(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned_map: dict[str, str] = {}
        for k, v in (value or {}).items():
            key_up = str(k).strip().upper()
            if key_up in _VALID_OPTION_KEYS:
                msg = _clean_multiline(str(v))
                if msg:
                    cleaned_map[key_up] = msg[:500]
        return cleaned_map


@dataclass(frozen=True, slots=True)
class TopicGroundingContext:
    curriculum_id: str
    curriculum_label: str
    semester: int
    subject_name: str
    subject_code: str | None
    unit_title: str
    topic_id: str
    topic_title: str
    topic_description: str | None
    syllabus_topics: list[str]
    learning_objectives: list[str]
    pci_source_document: str | None
    pci_source_page: str | None
    pci_source_url: str | None
    approved_material_blocks: list[str]
    grounded_source_labels: list[str]
    grounding_status: Literal["grounded", "needs_source_review"]
    source_review_required: bool
    grounding_note: str


def build_topic_grounding_context(
    *,
    curriculum_id: str,
    curriculum_label: str,
    subject: dict[str, Any],
    unit: dict[str, Any],
    topic: dict[str, Any],
    published_content_version: dict[str, Any] | None = None,
    registered_sources: list[dict[str, Any]] | None = None,
    admin_reference_material: str | None = None,
    admin_source_citation: str | None = None,
) -> TopicGroundingContext:
    """
    Separate official PCI syllabus scope from factual educational grounding material.
    Never invents citations, page numbers, or URLs. Flags needs_source_review when
    only bare syllabus headings are available.
    """
    syllabus_topics = [
        _clean_text(str(item))
        for item in (topic.get("syllabus_topics") or [])
        if _clean_text(str(item))
    ]
    approved_blocks: list[str] = []
    source_labels: list[str] = []

    pci_doc = _clean_optional_text(topic.get("source_document"))
    pci_page = _clean_optional_text(
        str(topic["source_page"]) if topic.get("source_page") is not None else None
    )
    pci_url = _clean_optional_text(topic.get("source_url"))
    if pci_doc:
        label = f"Official PCI Syllabus Scope: {pci_doc}"
        if pci_page:
            label += f" (Page {pci_page})"
        source_labels.append(label)

    objectives: list[str] = []
    if published_content_version and isinstance(published_content_version.get("content"), dict):
        content = published_content_version["content"]
        ver_label = published_content_version.get("version_label") or "1.0"
        intro = _clean_multiline(content.get("topic_introduction"))
        if intro:
            approved_blocks.append(f"Introduction: {intro}")
        objectives = [
            _clean_text(str(x))
            for x in (content.get("learning_objectives") or [])
            if _clean_text(str(x))
        ]
        for field_name, heading in (
            ("detailed_explanation", "Core Explanation"),
            ("key_points", "Key Facts"),
            ("exam_highlights", "Exam Highlights"),
            ("revision_summary", "Revision Summary"),
        ):
            entries = [
                _clean_multiline(str(x))
                for x in (content.get(field_name) or [])
                if _clean_multiline(str(x))
            ]
            if entries:
                approved_blocks.append(f"{heading}:\n" + "\n".join(f"- {e}" for e in entries[:15]))
        defs = content.get("definitions") or []
        if defs:
            def_lines = []
            for d in defs[:12]:
                if isinstance(d, dict) and d.get("term") and d.get("definition"):
                    def_lines.append(f"- {d['term']}: {d['definition']}")
            if def_lines:
                approved_blocks.append("Definitions:\n" + "\n".join(def_lines))
        if approved_blocks:
            source_labels.append(f"Approved CMS Study Content (v{ver_label})")
        for ref in (content.get("references") or [])[:8]:
            cleaned_ref = _clean_text(str(ref))
            if cleaned_ref:
                source_labels.append(cleaned_ref)

    for src in (registered_sources or [])[:5]:
        if src.get("extraction_status") == "stored_unextracted":
            # Stored PDF binary without extracted text cannot serve as verified factual grounding
            continue
        title = _clean_optional_text(src.get("title"))
        citation = _clean_optional_text(src.get("citation"))
        extracted = _clean_multiline(src.get("extracted_text"))
        provenance = _clean_optional_text(src.get("provenance"))
        if title and (extracted or citation):
            lbl = f"{title}" + (f" ({citation})" if citation else "")
            source_labels.append(lbl)
            approved_blocks.append(
                f"Registered Source '{title}': {extracted or citation or provenance or ''}".strip()
            )

    clean_admin_ref = _clean_multiline(admin_reference_material)
    clean_admin_cit = _clean_text(admin_source_citation)
    if clean_admin_cit and _URL_FRAGMENT_RE.search(clean_admin_cit):
        urls = _URL_FRAGMENT_RE.findall(clean_admin_cit)
        if any((not pci_url or u.rstrip(".,);") != pci_url) for u in urls):
            clean_admin_cit = _URL_FRAGMENT_RE.sub("", clean_admin_cit).strip()

    if clean_admin_ref:
        if len(clean_admin_ref) < 20:
            raise CMSValidationError(
                "Provided reference_material must be at least 20 characters when supplied."
            )
        approved_blocks.append(f"Admin-Provided Approved Reference Excerpt:\n{clean_admin_ref[:4000]}")
        source_labels.append(clean_admin_cit or "Admin-Provided Approved Reference Excerpt")
    elif clean_admin_cit:
        source_labels.append(clean_admin_cit)

    # Deduplicate source labels preserving order
    dedup_labels: list[str] = []
    seen_labels: set[str] = set()
    for lbl in source_labels:
        low = lbl.lower()
        if low not in seen_labels:
            seen_labels.add(low)
            dedup_labels.append(lbl)

    has_factual_source = bool(approved_blocks)
    if has_factual_source:
        grounding_status: Literal["grounded", "needs_source_review"] = "grounded"
        source_review_required = False
        grounding_note = (
            "Grounded in approved educational content/reference material scoped to the official PCI syllabus."
        )
    else:
        grounding_status = "needs_source_review"
        source_review_required = True
        grounding_note = (
            "Official PCI syllabus scope defines topic boundaries only; no approved educational "
            "source material is attached for this topic. Generated drafts are flagged for mandatory "
            "faculty source verification prior to approval."
        )

    return TopicGroundingContext(
        curriculum_id=curriculum_id,
        curriculum_label=curriculum_label,
        semester=int(subject["semester"]),
        subject_name=str(subject["name"]),
        subject_code=_clean_optional_text(subject.get("code")),
        unit_title=str(unit["title"]),
        topic_id=str(topic["topic_id"]),
        topic_title=str(topic["title"]),
        topic_description=_clean_optional_text(topic.get("description")),
        syllabus_topics=syllabus_topics,
        learning_objectives=objectives,
        pci_source_document=pci_doc,
        pci_source_page=pci_page,
        pci_source_url=pci_url,
        approved_material_blocks=approved_blocks,
        grounded_source_labels=dedup_labels,
        grounding_status=grounding_status,
        source_review_required=source_review_required,
        grounding_note=grounding_note,
    )


def _strip_json_fences(raw_text: str) -> str:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    elif cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


def _compose_full_explanation(item: GeneratedMCQSchema) -> str:
    parts = [item.explanation.strip()]
    wrong_keys = [k for k in _VALID_OPTION_KEYS if k != item.correct_option]
    distractor_lines = [
        f"- Option {k}: {item.distractor_rationales[k]}"
        for k in wrong_keys
        if k in item.distractor_rationales
    ]
    if distractor_lines:
        parts.append("Why other options are incorrect:\n" + "\n".join(distractor_lines))
    return "\n\n".join(parts)


def _sanitize_source_reference(
    raw_ref: str | None,
    grounding: TopicGroundingContext,
) -> tuple[str | None, bool]:
    """
    Ensure AI output never introduces ungrounded URLs or fabricated citations.
    Returns (sanitized_source_attribution, extra_review_flag).
    """
    cleaned = _clean_optional_text(raw_ref)
    if not cleaned:
        if grounding.grounded_source_labels:
            return "; ".join(grounding.grounded_source_labels[:3])[:480], False
        return None, False

    urls = _URL_FRAGMENT_RE.findall(cleaned)
    for found_url in urls:
        if not grounding.pci_source_url or found_url.rstrip(".,);") != grounding.pci_source_url:
            # Strip fabricated URL and mark extra review required
            return (
                (
                    "; ".join(grounding.grounded_source_labels[:3])[:480]
                    if grounding.grounded_source_labels
                    else "Requires faculty source verification (unverified AI URL removed)"
                ),
                True,
            )

    if grounding.grounding_status == "needs_source_review":
        # Do not accept textbook/page assertions invented without approved source material
        allowed_doc = (grounding.pci_source_document or "").lower()
        if allowed_doc and allowed_doc not in cleaned.lower():
            return (
                "; ".join(grounding.grounded_source_labels[:3])[:480]
                if grounding.grounded_source_labels
                else "PCI syllabus scope + AI draft — requires source review",
                True,
            )
    return cleaned[:480], False


class AIQuestionGenerator:
    """Controlled batch generator using Google Gemini for B.Pharm MCQs."""

    def __init__(self, gemini_client: Any = None, *, model_name: str | None = None) -> None:
        self._client = gemini_client
        settings = get_settings()
        self.model_name = (model_name or settings.gemini_question_model).strip() or "gemini-2.5-flash"

    def _resolve_client(self) -> Any:
        if self._client is not None:
            return self._client
        settings = get_settings()
        if not settings.gemini_api_key.strip():
            raise AIConfigurationError(
                "GEMINI_API_KEY is not configured on the backend server."
            )
        return get_gemini_client()

    @staticmethod
    def build_prompt(
        *,
        grounding: TopicGroundingContext,
        difficulty: DifficultyLevel,
        count: int,
        existing_stems: list[str],
    ) -> str:
        difficulty_guidance = {
            "easy": "Recall and core conceptual definitions clearly aligned with B.Pharm foundational understanding.",
            "medium": "Application, mechanism/classification comparison, formulation rationale, or clinical/analytical reasoning.",
            "hard": "Multi-step pharmaceutical problem solving, subtle exceptions, drug-interaction/SAR synthesis, or regulatory calculation.",
        }[difficulty]

        scope_lines = [
            f"Curriculum Track: {grounding.curriculum_label} ({grounding.curriculum_id})",
            f"Semester: {grounding.semester}",
            f"Subject: {grounding.subject_code + ' - ' if grounding.subject_code else ''}{grounding.subject_name}",
            f"Unit: {grounding.unit_title}",
            f"Topic: {grounding.topic_title}",
        ]
        if grounding.topic_description:
            scope_lines.append(f"Topic Description: {grounding.topic_description}")
        if grounding.syllabus_topics:
            scope_lines.append(
                "Official PCI Syllabus Scope:\n"
                + "\n".join(f"- {s}" for s in grounding.syllabus_topics[:30])
            )
        if grounding.learning_objectives:
            scope_lines.append(
                "Learning Objectives:\n"
                + "\n".join(f"- {obj}" for obj in grounding.learning_objectives[:12])
            )

        material_section = (
            "APPROVED EDUCATIONAL SOURCE MATERIAL (ground factual claims here first):\n"
            + "\n\n".join(grounding.approved_material_blocks)
            if grounding.approved_material_blocks
            else (
                "APPROVED SOURCE MATERIAL: None attached beyond the official PCI syllabus scope above.\n"
                "Ground questions only in well-established, standard B.Pharm academic science matching this exact PCI topic scope. "
                "Do NOT invent any textbook titles, page numbers, citations, or URLs."
            )
        )

        allowed_sources = (
            "\n".join(f"- {lbl}" for lbl in grounding.grounded_source_labels)
            if grounding.grounded_source_labels
            else "- Official PCI Syllabus Scope (no external citation)"
        )

        existing_block = (
            "EXISTING QUESTIONS TO AVOID DUPLICATING:\n"
            + "\n".join(f"- {s[:180]}" for s in existing_stems[:50])
            if existing_stems
            else "EXISTING QUESTIONS TO AVOID DUPLICATING: None yet."
        )

        return (
            f"You are an expert B.Pharm pharmacy educator generating {count} high-precision MCQs.\n\n"
            "CURRICULUM BOUNDARIES:\n"
            + "\n".join(scope_lines)
            + "\n\n"
            + material_section
            + "\n\nALLOWED SOURCE REFERENCES (copy verbatim or return null; NEVER invent books, pages, DOIs, or URLs):\n"
            + allowed_sources
            + "\n\n"
            + existing_block
            + "\n\nSTRICT GENERATION RULES:\n"
            f"1. Generate exactly {count} distinct MCQs at difficulty '{difficulty}': {difficulty_guidance}\n"
            "2. Every question MUST stay strictly inside the Topic and Official PCI Syllabus Scope above.\n"
            "3. Provide exactly 4 distinct answer options labeled A, B, C, and D.\n"
            "4. Exactly ONE option may be correct. Do NOT use 'All of the above', 'None of the above', or 'Both A and B'.\n"
            "5. Include a clear scientific explanation for why `correct_option` is right AND concise `distractor_rationales` for the 3 wrong keys.\n"
            "6. NEVER fabricate textbook citations, page numbers, guidelines, or URLs.\n\n"
            "Return valid JSON ONLY as an object with key `questions`, where each item matches:\n"
            '{"questions":[{"stem":"...","options":[{"key":"A","text":"..."},{"key":"B","text":"..."},{"key":"C","text":"..."},{"key":"D","text":"..."}],"correct_option":"A","explanation":"...","distractor_rationales":{"B":"...","C":"...","D":"..."},"difficulty":"'
            + difficulty
            + '","source_reference":null,"tags":["topic-tag"]}]}'
        )

    async def generate_batch(
        self,
        *,
        grounding: TopicGroundingContext,
        difficulty: DifficultyLevel,
        count: int,
        existing_normalized_stems: list[str],
        existing_raw_stems: list[str],
    ) -> dict[str, Any]:
        client = self._resolve_client()
        prompt = self.build_prompt(
            grounding=grounding,
            difficulty=difficulty,
            count=count,
            existing_stems=existing_raw_stems,
        )

        config = genai_types.GenerateContentConfig(
            temperature=0.3,
            response_mime_type="application/json",
        )

        try:
            response = await asyncio.to_thread(
                client.models.generate_content,
                model=self.model_name,
                contents=prompt,
                config=config,
            )
        except Exception as exc:
            logger.warning(
                "Gemini generation failed for topic=%s difficulty=%s: %s",
                grounding.topic_id,
                difficulty,
                type(exc).__name__,
            )
            raise AIProviderError(
                f"AI provider request failed ({type(exc).__name__})."
            ) from exc

        raw_text = (getattr(response, "text", None) or "").strip()
        if not raw_text:
            raise AIProviderError("AI provider returned an empty response.")

        try:
            parsed = json.loads(_strip_json_fences(raw_text))
        except json.JSONDecodeError as exc:
            raise AIProviderError("AI provider returned malformed non-JSON output.") from exc

        raw_items = parsed.get("questions") if isinstance(parsed, dict) else parsed
        if not isinstance(raw_items, list):
            raise AIProviderError("AI provider JSON must contain a 'questions' array.")

        accepted: list[dict[str, Any]] = []
        invalid_items: list[dict[str, Any]] = []
        duplicate_items: list[dict[str, Any]] = []
        seen_norms = list(existing_normalized_stems)

        for idx, raw_item in enumerate(raw_items[: max(count * 3, 20)]):
            if len(accepted) >= count:
                break
            if not isinstance(raw_item, dict):
                invalid_items.append(
                    {"index": idx, "reason": "Generated item is not a JSON object."}
                )
                continue

            try:
                validated = GeneratedMCQSchema.model_validate(raw_item)
            except Exception as exc:
                invalid_items.append(
                    {
                        "index": idx,
                        "stem_preview": str(raw_item.get("stem", ""))[:100],
                        "reason": str(exc),
                    }
                )
                continue

            if validated.difficulty != difficulty:
                invalid_items.append(
                    {
                        "index": idx,
                        "stem_preview": validated.stem[:100],
                        "reason": f"Expected difficulty '{difficulty}', got '{validated.difficulty}'.",
                    }
                )
                continue

            if is_near_duplicate_stem(validated.stem, seen_norms):
                duplicate_items.append(
                    {
                        "index": idx,
                        "stem_preview": validated.stem[:100],
                        "reason": "Duplicate or near-duplicate of an existing topic question.",
                    }
                )
                continue

            sanitized_ref, extra_review = _sanitize_source_reference(
                validated.source_reference, grounding
            )
            full_explanation = _compose_full_explanation(validated)
            seen_norms.append(normalize_stem_text(validated.stem))

            accepted.append(
                {
                    "topic_id": grounding.topic_id,
                    "curriculum_id": grounding.curriculum_id,
                    "difficulty": difficulty,
                    "source_type": "ai_generated",
                    "ai_model": self.model_name,
                    "stem": validated.stem,
                    "stem_hash": stem_sha256(validated.stem),
                    "options": [opt.model_dump() for opt in validated.options],
                    "correct_option": validated.correct_option,
                    "explanation": full_explanation,
                    "distractor_rationales": validated.distractor_rationales,
                    "source_document": grounding.pci_source_document,
                    "source_page": grounding.pci_source_page,
                    "source_url": grounding.pci_source_url,
                    "source_attribution": sanitized_ref,
                    "source_grounding_status": (
                        "needs_source_review"
                        if (grounding.source_review_required or extra_review)
                        else grounding.grounding_status
                    ),
                    "source_review_required": bool(
                        grounding.source_review_required or extra_review
                    ),
                    "tags": validated.tags[:10],
                }
            )

        return {
            "accepted": accepted,
            "invalid_items": invalid_items,
            "duplicate_items": duplicate_items,
            "raw_count": len(raw_items),
        }
