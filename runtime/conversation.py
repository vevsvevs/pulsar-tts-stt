"""Wyoming 1.12 contract for the optional local smart-home backend.

This is the protocol boundary, not a GigaEdge inference engine. The gateway must
only advertise it after a verified native backend has been installed and enabled.
"""

import asyncio
import logging
import os
import diagnostics
from dataclasses import dataclass

from worker import StartupReported
from wyoming.asr import Transcript
from wyoming.error import Error
from wyoming.handle import Handled, NotHandled
from wyoming.info import Attribution, HandleModel, HandleProgram
from wyoming.server import AsyncEventHandler

LOG = logging.getLogger('pulsar.conversation')


@dataclass(frozen=True)
class Reply:
    text: str
    handled: bool
    continue_conversation: bool = False


def program():
    name = 'Pulsar Conversation' + (' Dev' if os.getenv('PULSAR_CHANNEL') == 'dev' else '')
    attr = Attribution(name='GigaChat Team', url='https://huggingface.co/ai-sage/GigaEdge-LLM')
    model = HandleModel(name='gigaedge', description='GigaEdge LLM', version=None,
                        attribution=attr, installed=True, languages=['ru'])
    return HandleProgram(name=name, description=name, version=None, installed=True,
                         attribution=attr, models=[model], supports_home_control=True)


async def respond(backend, event):
    if not Transcript.is_type(event.type):
        return Error(code='expected_transcript', text='Expected transcript').event()
    request = Transcript.from_event(event)
    if not isinstance(request.text, str) or not request.text.strip() or len(request.text) > 16000:
        return NotHandled(text='Пустой или слишком длинный запрос.').event()
    if request.language and request.language.replace('_', '-').split('-')[0].lower() != 'ru':
        return NotHandled(text='Этот агент поддерживает русский язык.').event()
    ctx = request.context if isinstance(request.context, dict) else {}
    diagnostics.dialogue('запрос', request.text)
    try:
        result = await backend.ask(request.text, ctx)
        if not isinstance(result, Reply) or not result.text.strip():
            raise ValueError('Invalid native backend reply')
    except Exception as exc:
        # Never log utterances, credentials, device names, or tool payloads.
        diagnostics.failure(exc)
        if not isinstance(exc, StartupReported) and diagnostics.current() is None:
            LOG.error('Conversation backend failed: %s', type(exc).__name__)
        return NotHandled(text='Локальный разговорный движок недоступен.').event()
    diagnostics.dialogue('ответ', result.text)
    diagnostics.field('результат', 'продолжение' if result.continue_conversation else
                      'обработан' if result.handled else 'отклонён')
    if not result.handled and diagnostics.current():
        diagnostics.current().warnings.append('команда не обработана')
    response = (Handled(text=result.text, continue_conversation=result.continue_conversation)
                if result.handled else NotHandled(text=result.text))
    return response.event()


def handler_factory(backend):
    """The native adapter must implement ask(text, context) -> Reply.

    It is responsible for a context-isolated dialogue and authorized Assist tools.
    Wyoming receives only the completed result, never unvalidated tool calls.
    """
    lock = asyncio.Lock()

    class Handler(AsyncEventHandler):
        async def handle_event(self, event):
            async with lock:
                await self.write_event(await respond(backend, event))
            return Transcript.is_type(event.type)

    return Handler
