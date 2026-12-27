class BuilderWorkflowError(ValueError):
    """Raised when a Builder lifecycle transition is not permitted."""


class SemanticBaselineDrift(BuilderWorkflowError):
    """The executable UI cannot be reproduced from the selected semantic source."""

    def __init__(self, detail: str, *, commands=()):
        super().__init__(detail)
        self.commands = tuple(commands)


class PrototypeBriefUnavailable(SemanticBaselineDrift):
    """The graph refers to a Brief whose exact admission was not retained."""

    def __init__(self, *, brief_ref, brief_digest):
        super().__init__("the retained Prototype Brief is required to verify typed automation requirements")
        self.brief_ref = brief_ref
        self.brief_digest = brief_digest


class PreviewOperationSuperseded(ValueError):
    """A different operation now owns the selected Preview."""
