"""Document load with `from_disk`: the document is a file on the server's disk with the files it
imports (session_files.py)."""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from .API_models import DocumentLoadRequest, DocumentLoadResponse


class DocumentFileLoadRequest(DocumentLoadRequest):
    file_path: Optional[str] = Field(
        default=None,
        description="The theory file the text comes from (absolute): the theory in its header "
                    "must have the name of the file, and the verdict is about this file.",
    )
    from_disk: bool = Field(
        default=False,
        description="With report and file_path: the document is that file "
                    "on the server's disk together with every "
                    "theory it imports from source; later loads check only what changed in "
                    "any of them, and the report covers the imported files (`imports`).",
    )


class Verdict(BaseModel):
    """services/verdict.py: may the checked file be called proved?"""

    # clean | errors | still checking | outdated | incomplete | unknown
    state: Optional[str] = None
    state_detail: Optional[str] = None  # why it is not clean, and the call that helps
    waits_for: Optional[str] = None  # the unfinished files and commands
    heap_changed: List[Dict[str, Any]] = Field(default_factory=list)  # {file, session}


class DocumentVerdictResponse(DocumentLoadResponse, Verdict):
    """The answer of a load; the verdict is there with ``report``."""
