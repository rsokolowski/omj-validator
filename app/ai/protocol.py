"""AI Provider Protocol - defines contract for all AI providers."""

from pathlib import Path
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from ..models import (
    DisputeResult,
    ExercisesResult,
    LinkResult,
    PrivateExtractionResult,
    PrivateTaskMeta,
    RefineResult,
    SubmissionResult,
    SuggestResult,
)
from .requests import GradeReview


@runtime_checkable
class AIProvider(Protocol):
    """Protocol defining the interface for AI solution analyzers."""

    provider_name: str  # "gemini" | "anthropic"
    model_name: str

    async def analyze_solution(
        self,
        task_pdf_path: Path,
        solution_pdf_path: Optional[Path],
        image_paths: list[Path],
        task_number: int,
        etap: str = "etap2",
        solution_text: Optional[str] = None,
    ) -> SubmissionResult:
        """
        Analyze a student's solution.

        Args:
            task_pdf_path: Path to the task PDF
            solution_pdf_path: Path to the official solution PDF (for reference)
            image_paths: Paths to uploaded images of student's solution
            task_number: The task number (1-7 for etap1, 1-5 for etap2/etap3)
            etap: The competition stage ("etap1", "etap2", or "etap3")
            solution_text: Typed solution, plain text with $LaTeX$; None when photos only

        Returns:
            SubmissionResult with score and feedback
        """
        ...

    async def analyze_solution_stream(
        self,
        task_pdf_path: Path,
        solution_pdf_path: Optional[Path],
        image_paths: list[Path],
        task_number: int,
        etap: str = "etap2",
        on_thinking: Optional[Callable[[str], Any]] = None,
        on_feedback: Optional[Callable[[str], Any]] = None,
        on_upload_complete: Optional[Callable[[], Any]] = None,
        solution_text: Optional[str] = None,
    ) -> SubmissionResult:
        """analyze_solution, streaming thinking/feedback text through the callbacks (grading worker)."""
        ...

    async def extract_private_tasks(self, image_paths: list[Path]) -> PrivateExtractionResult:
        """Read every problem statement off photos of a page (private tasks)."""
        ...

    async def generate_private_task_meta(self, title: str, content: str) -> PrivateTaskMeta:
        """Hints, category and difficulty for a private task statement."""
        ...

    async def analyze_private_solution_stream(
        self,
        task_title: str,
        task_content: str,
        image_paths: list[Path],
        on_thinking=None,
        on_upload_complete=None,
        solution_text: Optional[str] = None,
    ) -> SubmissionResult:
        """Grade a solution to a private task (no official solution exists)."""
        ...

    async def review_grade(self, review: GradeReview) -> DisputeResult:
        """A second look at a grade the student disputes (same material as the grading)."""
        ...

    async def refine_pattern(
        self,
        draft: dict,
        source_text: Optional[str],
        history: list[dict],
        current: dict,
        candidates: list[dict],
    ) -> RefineResult:
        """One turn of the refine conversation (reply, versions with tasks, verdict, questions)."""
        ...

    async def suggest_patterns(self, task_text: str, feedback: str, draft: Optional[str]) -> SuggestResult:
        """Patterns worth remembering, from a graded solution's feedback."""
        ...

    async def link_pattern_tasks(self, pattern: dict, candidates: list[dict]) -> LinkResult:
        """Pick the candidate OMJ tasks that exercise a pattern."""
        ...

    async def generate_pattern_exercises(self, pattern: dict, count: int, previous: list[str]) -> ExercisesResult:
        """``count`` drill exercises for a pattern, unlike the ``previous`` statements."""
        ...

    def get_timeout(self) -> int:
        """Return timeout in seconds for this provider."""
        ...

    async def ping(self) -> None:
        """Minimal request to verify key + model; raises AIProviderError."""
        ...
