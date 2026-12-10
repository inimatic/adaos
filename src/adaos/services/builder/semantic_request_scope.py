"""Caller-selected project fence propagated into native Builder execution."""
from contextlib import contextmanager
from contextvars import ContextVar

_TARGET = ContextVar('builder_semantic_request_target', default=None)
_REVIEWED_EDIT = ContextVar('builder_reviewed_chat_edit', default=None)
_EDIT_FIELDS = (
    'project_ref', 'change_ref', 'prototype_revision', 'webspace_id',
    'source_message_id', 'conversation_id', 'thread_id', 'response_id', 'input_text',
)


@contextmanager
def confirmed_decision(choice):
    """Keep the original signed edit identity across the package's apply callback."""
    expected = None
    if choice.get('operation') == 'builder.prototype.edit':
        expected = {key: choice.get(key) for key in _EDIT_FIELDS}
    token = _REVIEWED_EDIT.set(expected)
    try:
        yield
    finally:
        _REVIEWED_EDIT.reset(token)


def matches_reviewed_edit(submission):
    expected = _REVIEWED_EDIT.get()
    if expected is None:
        return False
    if expected != submission or not all(isinstance(value, str) and value for value in expected.values()):
        raise ValueError('The prototype request does not match the confirmed edit in this conversation')
    return True


@contextmanager
def request_target(project_ref):
    token = _TARGET.set(project_ref)
    try:
        yield
    finally:
        _TARGET.reset(token)


def current_target():
    return _TARGET.get()
