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


def matches_reviewed_edit_intake(project_ref, change_ref, source_message_ids, request):
    """Recognize the compatibility intake of the edit already authorized for this Change."""
    expected = _REVIEWED_EDIT.get()
    if not expected or expected.get('project_ref') != project_ref or expected.get('change_ref') != change_ref:
        return False
    author_sources = {expected.get('response_id'), expected.get('source_message_id')}
    if None in author_sources or len(author_sources) != 2 or set(source_message_ids) != author_sources:
        return False
    from .discussion import _legacy_intake_summary

    return bool(expected.get('input_text')) and _legacy_intake_summary(expected['input_text']) == request


@contextmanager
def request_target(project_ref):
    token = _TARGET.set(project_ref)
    try:
        yield
    finally:
        _TARGET.reset(token)


def current_target():
    return _TARGET.get()
