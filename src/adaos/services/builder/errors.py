class BuilderWorkflowError(ValueError):
    """Raised when a Builder lifecycle transition is not permitted."""


class SemanticBaselineDrift(BuilderWorkflowError):
    """The executable UI cannot be reproduced from the selected semantic source."""

    def __init__(self, detail: str, *, commands=()):
        super().__init__(detail)
        self.commands = tuple(commands)


class PreviewOperationSuperseded(ValueError):
    """A different operation now owns the selected Preview."""
