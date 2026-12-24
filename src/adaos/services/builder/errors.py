class BuilderWorkflowError(ValueError):
    """Raised when a Builder lifecycle transition is not permitted."""


class PreviewOperationSuperseded(ValueError):
    """A different operation now owns the selected Preview."""
