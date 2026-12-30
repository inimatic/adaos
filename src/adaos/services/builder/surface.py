"""Localized, semantic presentation for the Builder control surface.

Command identity is deliberately separate from translated labels.  The
surface catalog is small and deterministic; package authors can replace the
presentation later without changing workflow commands or action tokens.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


BUILDER_SURFACE_CATALOG_VERSION = 2
BUILDER_SURFACE_DEFAULT_LOCALE = "en"
BUILDER_SURFACE_LOCALES = ("en", "ru")

_ACTION_LABELS: dict[str, dict[str, str]] = {
    "builder.project.create": {"en": "Create an application draft", "ru": "Создать черновик приложения"},
    "builder.project.select": {"en": "Continue project", "ru": "Продолжить проект"},
    "builder.process.inspect": {"en": "Show process", "ru": "Показать процесс"},
    "builder.change.plan": {"en": "Refine project", "ru": "Доработать проект"},
    "builder.change.plan_and_start": {"en": "Approve and start", "ru": "Утвердить и запустить"},
    "builder.change.extend": {"en": "Add requirement", "ru": "Добавить требование"},
    "builder.prototype.edit": {"en": "Correct prototype", "ru": "Исправить прототип"},
    "builder.prototype.create_first": {"en": "Create the first prototype", "ru": "Создать первый прототип"},
    "builder.prototype.approve": {"en": "Approve prototype", "ru": "Согласовать прототип"},
    "builder.implementation.start": {"en": "Start implementation", "ru": "Начать автоматизацию"},
    "builder.implementation.iterate": {"en": "Continue implementation", "ru": "Доработать автоматизацию"},
    "builder.prototype.derive": {"en": "Return result to prototype", "ru": "Вернуть результат в прототип"},
    "builder.verification.accept": {"en": "Accept verification", "ru": "Принять проверку"},
    "builder.trial.prepare": {"en": "Start trial", "ru": "Начать апробацию"},
    "builder.trial.accept": {"en": "Accept trial", "ru": "Принять апробацию"},
    "builder.trial.reject": {"en": "Request changes", "ru": "Вернуть на доработку"},
    "builder.recovery.checkpoint": {"en": "Resume the saved Forge checkpoint", "ru": "Продолжить сохранённый результат в Forge"},
    "builder.recovery.coverage": {"en": "Complete the missing component checkpoints", "ru": "Завершить сохранение всех компонентов"},
    "builder.recovery.finalize": {"en": "Finish the validated result", "ru": "Завершить проверенный результат"},
    "builder.publication.publish": {"en": "Begin publication", "ru": "Начать публикацию"},
    "builder.publication.open": {"en": "Open published project", "ru": "Открыть опубликованный проект"},
    "builder.publication.place": {"en": "Place in Webspace", "ru": "Разместить в Webspace"},
    "builder.trial.open": {"en": "Open trial", "ru": "Открыть апробацию"},
    "builder.change.cancel": {"en": "Cancel change", "ru": "Отменить изменение"},
    "builder.preview.prototype": {"en": "Preview prototype", "ru": "Показать прототип"},
    "builder.preview.active": {"en": "Preview implementation", "ru": "Показать автоматизацию"},
    "builder.preview.trial": {"en": "Preview beta trial", "ru": "Показать beta-апробацию"},
    "builder.preview.publication": {"en": "Preview publication", "ru": "Показать публикацию"},
    "builder.project.list": {"en": "Show projects", "ru": "Показать проекты"},
    "builder.preview.link": {"en": "Preview link", "ru": "Ссылка на Preview"},
    "builder.help": {"en": "Help", "ru": "Помощь"},
}

_INPUT_PROMPTS: dict[str, dict[str, str]] = {
    "builder.project.create": {
        "en": "What would you like the new application to do, and what shall we call it?",
        "ru": "Что должно делать новое приложение и как его назвать?",
    },
    "builder.change.plan": {
        "en": "Describe what should be changed. Builder will turn the request into Issues and a Change.",
        "ru": "Опишите, что нужно изменить. Строитель разложит запрос на Issues и Change.",
    },
    "builder.change.extend": {
        "en": "Describe a new requirement. It will extend the current Change and be included in the next prototype revision.",
        "ru": "Опишите новое требование. Оно расширит текущий Change и будет учтено в следующей ревизии прототипа.",
    },
    "builder.prototype.edit": {
        "en": "Describe what should be corrected in the current prototype without expanding the agreed scope.",
        "ru": "Опишите, что нужно исправить в текущем прототипе, не расширяя согласованный объём изменения.",
    },
    "builder.implementation.iterate": {
        "en": "Describe what should be corrected in the current implementation.",
        "ru": "Опишите, что нужно исправить в текущей реализации.",
    },
    "builder.trial.reject": {
        "en": "What did you observe in this Trial, and what should change? I'll include your feedback in the review.",
        "ru": "Что вы увидели при проверке Trial и что нужно исправить? Я приложу ваше замечание к решению.",
    },
    "builder.publication.place": {
        "en": "Enter the target Workspace Webspace id for the published project.",
        "ru": "Укажите id целевого Workspace Webspace для опубликованного проекта.",
    },
}


def normalize_builder_locale(value: Any) -> str:
    token = str(value or "").strip().lower().replace("_", "-").split("-", 1)[0]
    return token if token in BUILDER_SURFACE_LOCALES else BUILDER_SURFACE_DEFAULT_LOCALE


_TURN_DECISIONS = {
    "interface_locales_saved": {
        "en": "Builder saved the interface languages for new Prototype work.",
        "ru": "Builder сохранил набор языков для нового интерфейса.",
    },
    "locale_delta_ready": {
        "en": "Builder identified the missing translations. The localization delta preserves existing wording.",
        "ru": "Builder определил, каких переводов не хватает. В дельту локализации входят только эти строки.",
    },
    "locale_current": {
        "en": "This language already covers the localized interface keys in this Prototype.",
        "ru": "Для этого языка уже есть переводы всех ключей локализации текущего прототипа.",
    },
    "semantic_source_current": {
        "en": "The working Prototype already uses the migrated source.",
        "ru": "Рабочий прототип уже использует источник после миграции.",
    },
    "prototype_launch_preparing": {
        "en": "Prototype · Confirmation received. Preparing to start.",
        "ru": "Прототип · Подтверждение получено. Готовлю запуск.",
    },
    "prototype_launch_dispatched": {
        "en": "Prototype · The generation job was accepted.",
        "ru": "Прототип · Задача на сборку принята.",
    },
    "prototype_launch_completed": {
        "en": "Prototype · A new revision is ready for review.",
        "ru": "Прототип · Новая редакция готова к проверке.",
    },
    "prototype_launch_input_required": {
        "en": "Prototype · More information is needed before starting.",
        "ru": "Прототип · Для запуска нужно уточнение.",
    },
    "prototype_visible_target_required": {
        "en": "Your request is saved. Tell me which screen and visible controls you want to change so I can prepare the Preview.",
        "ru": "Запрос сохранён. Уточните экран и подписи элементов, которые нужно изменить. По ним я подготовлю предпросмотр.",
    },
    "prototype_current_source_unavailable": {
        "en": "Your request is saved. Builder could not verify the current interface for this edit. "
              "Use Dev tickets to report this problem from the current Change.",
        "ru": "Запрос сохранён. Builder не смог проверить текущий интерфейс для этой правки. "
              "Сообщить о сбое можно через Dev tickets в текущем изменении.",
    },
    "semantic_implementation_resolution_required": {
        "en": "Your request is saved in this conversation. The Prototype and the working implementation differ after Automation. "
              "For a label edit, specify the current and new text in quotes and its language. "
              "For a behavior change, tell me which command should act on which file or folder and how it should be invoked. "
              "I can use that decision to prepare an implementation change.",
        "ru": "Запрос сохранён в этом диалоге. После автоматизации прототип и рабочая реализация расходятся. "
              "Если меняем подпись, укажите текущий и новый текст в кавычках и язык. "
              "Если меняем поведение, уточните, какая команда должна работать с каким файлом или папкой и как её вызывать. "
              "По этому решению я подготовлю изменение реализации.",
    },
    "semantic_implementation_command_resolution": {
        "en": "Your request is saved. The working implementation differs from the completed Automation result for {commands}. "
              "Should I preserve the last verified command behavior, or should the new behavior be included in this Change? "
              "For new behavior, specify the destination and whether the same rule applies from the menu and the keyboard.",
        "ru": "Запрос сохранён. Рабочая реализация расходится с результатом завершённой автоматизации для команд «{commands}». "
              "Сохранить последнее проверенное поведение или включить новое в это изменение? "
              "Для нового поведения укажите адресат и должно ли правило одинаково действовать из меню и с клавиатуры.",
    },
    "prototype_launch_rejected": {
        "en": "Prototype · The launch was rejected.",
        "ru": "Прототип · Запуск отклонён.",
    },
    "prototype_launch_failed": {
        "en": "Prototype · Work stopped with an error.",
        "ru": "Прототип · Работа остановилась из-за ошибки.",
    },
    "prototype_launch_cancelled": {
        "en": "Prototype · The launch was cancelled.",
        "ru": "Прототип · Запуск отменён.",
    },
    "prototype_launch_unconfirmed": {
        "en": "Prototype · The launch could not be confirmed.",
        "ru": "Прототип · Запуск не подтверждён.",
    },
    "dialogue_cancelled": {"en": "This dialogue request was cancelled.", "ru": "Запрос в этом диалоге отменён."},
    "dialogue_root_upgrade": {
        "en": "The Root server needs an update to accept private API requests. Once its operator updates the service, send your question here again.",
        "ru": "Чтобы обработать личный запрос к API, серверу Root нужно обновление. После обновления сервиса оператором повторите вопрос здесь.",
    },
    "dialogue_private_route": {
        "en": "The Hub could not start this private request. Ask the Hub owner to check its certificate and its connection to the executing Root, then send your message again.",
        "ru": "Hub не смог запустить личный запрос. Попросите владельца Hub проверить его сертификат и подключение к исполняющему Root, затем повторите сообщение.",
    },
    "dialogue_recovery_access": {"en": "Builder could not read the original result with the current connection. Check the selected connection in Development.",
                                 "ru": "Builder не смог прочитать исходный результат с текущим подключением. Проверьте выбранное подключение в разделе «Разработка»."},
    "dialogue_recovery_context": {"en": "The saved model step is complete. Builder needs the current project context to continue. Send “Continue” in this conversation.",
                                  "ru": "Сохранённый шаг модели завершён. Для продолжения Builder нужен актуальный контекст проекта. Напишите «Продолжить» в этой теме."},
    "dialogue_outcome_unknown": {"en": "Builder could not confirm the provider's final result. The original request is saved in this conversation. Starting a new attempt requires your decision.",
                                 "ru": "Builder не получил подтверждения результата от провайдера. Исходный запрос сохранён в этой теме. Новая попытка требует вашего решения."},
    "dialogue_already_dispatched": {
        "en": "The provider had already started this request when you stopped waiting. Its usage may count toward your plan.",
        "ru": "Когда вы остановили ожидание, провайдер уже выполнял запрос. Расход может быть учтён в подписке.",
    },
    "dialogue_personal_limit": {"en": "Your personal ChatGPT plan has reached a usage limit. Check usage in ChatGPT and repeat this message when usage becomes available.",
                               "ru": "Личный план ChatGPT достиг лимита. Проверьте расход в ChatGPT и повторите сообщение, когда лимит обновится."},
    "dialogue_personal_unavailable": {"en": "Your personal ChatGPT plan is temporarily unavailable for this request. Return to this chat and repeat the message later.",
                                     "ru": "Личный план ChatGPT сейчас недоступен для этого запроса. Вернитесь в этот чат и повторите сообщение позже."},
    "draft_plan": {"en": "The proposed plan is ready to review.", "ru": "Предложенный план готов к просмотру."},
    "draft_project": {"en": "Review the proposed project.", "ru": "Проверьте предложение о создании проекта."},
    "draft_selection": {"en": "Review the project selection.", "ru": "Проверьте выбор проекта."},
    "draft_action": {"en": "The action is ready to submit.", "ru": "Действие подготовлено к отправке."},
    "choose_review": {"en": "Choose the question you are answering.", "ru": "Выберите вопрос, на который отвечаете."},
    "no_review": {"en": "There is no current decision for this reply. Open the project status.",
                  "ru": "Для этого ответа нет текущего решения. Откройте состояние проекта."},
    "choose_project": {"en": "Specify the project you mean.", "ru": "Уточните, какой проект вы имеете в виду."},
    "current_review": {"en": "Open the current review to record your decision.",
                       "ru": "Откройте текущую приёмку и укажите ваше решение."},
    "changed_review": {"en": "The review changed. Open the current question.",
                       "ru": "Приёмка изменилась. Откройте текущий вопрос."},
    "confirm": {"en": "Review the proposed action before confirming.",
                "ru": "Проверьте предложенное действие перед подтверждением."},
    "unavailable": {"en": "Read the current process status and available actions.",
                    "ru": "Откройте текущее состояние процесса и доступные действия."},
    "select_dialogue_model": {"en": "Select the conversation model and account in Development, then repeat your request here.",
                              "ru": "Выберите разговорную модель и аккаунт в разделе «Разработка», затем повторите запрос здесь."},
    "dialogue_rate_limit": {"en": "The API model reached its request limit. Wait a little and repeat this message.",
                            "ru": "Достигнут лимит запросов к API-модели. Немного подождите и повторите сообщение."},
    "dialogue_capacity_busy": {"en": "The dialogue service is busy processing other requests. Wait a little and repeat this message in the same chat.",
                               "ru": "Сервис диалога сейчас обрабатывает другие запросы. Немного подождите и повторите сообщение в этом чате."},
    "dialogue_api_access": {"en": "Root denied access to the selected API model. Check the API connection and model access in Development, then repeat your message here.",
                            "ru": "Root отклонил запрос к выбранной API-модели. Проверьте подключение API и доступ к модели в настройках разработки, затем повторите сообщение здесь."},
    "dialogue_reconnect": {"en": "Open Subscriptions and verify the ChatGPT connection, then repeat your request here.",
                          "ru": "Откройте «Подписки» и проверьте подключение ChatGPT, затем повторите запрос здесь."},
    "dialogue_provider_unavailable": {"en": "The selected model is temporarily unavailable. Repeat the message in this conversation.",
                                      "ru": "Выбранная модель временно недоступна. Повторите сообщение в этом диалоге."},
    "dialogue_project_model": {"en": "This project uses {model} ({channel}). You can change its dialogue model in Builder.",
                              "ru": "Для этого проекта выбрана модель {model} ({channel}). Вы можете изменить модель диалога в Builder."},
    "dialogue_current_reviews": {"en": "You can open the result awaiting your review.",
                                 "ru": "Вы можете открыть результат, который ждёт вашей проверки."},
    "dialogue_invalid_response": {"en": "Builder could not verify the model's answer. Open the project status or repeat the question.",
                                 "ru": "Builder не смог проверить ответ модели. Откройте состояние проекта или повторите вопрос."},
    "discussion_review_required": {"en": "The reviewed discussion scope is no longer current. Your draft is retained. Ask to see and approve the current plan; no work was started.",
                                  "ru": "Условия плана обсуждения изменились. Черновик сохранён. Попросите показать и утвердить актуальный план; работа не запущена."},
    "dialogue_research_unavailable": {"en": "Public search is unavailable with this selected model. No paid fallback or application action was started. Try public research later or select a model that supports web search.",
                                      "ru": "Публичный поиск недоступен у выбранной модели. Другой тариф и действия приложения не запускались. Повторите поиск позже или выберите модель с поддержкой поиска."},
    "project_catalog_busy": {"en": "The application catalog is being updated. Your request is retained in Builder intake; its project could not be verified yet. No model or work was started. Repeat the request in the selected project when the catalog is ready.",
                             "ru": "Каталог приложений обновляется. Запрос сохранён во входящем диалоге Builder: пока нельзя проверить проект. Модель и работа не запускались. Повторите запрос в выбранном проекте, когда каталог будет готов."},
    "selected_project_unavailable": {"en": "Builder could not open the selected application's chat. Your message is saved in Builder intake. Open the project from My Applications and try again. If you have just created it, complete its setup first.",
                                     "ru": "Builder пока не может открыть чат выбранного приложения. Сообщение сохранено во входящем диалоге. Откройте проект через «Мои приложения» и повторите запрос. Если вы только что создали проект, сначала завершите создание."},
    "name_copy_target_and_language": {"en": 'Name one visible element in quotes and specify a language. For example: Suggest a shorter title for the view "Equipment" in English.',
                                     "ru": "Укажите одну видимую надпись в кавычках и язык. Например: Предложи короткое название для вида «Оборудование» на русском."},
    "copy_target_not_found": {"en": "I could not find that label in the current Prototype. Copy the visible text and say whether it is a view, section or field.",
                              "ru": "Такой надписи нет в текущем прототипе. Скопируйте видимый текст и укажите, где он находится: в названии вида, раздела или поля."},
    "copy_target_ambiguous": {"en": "Several elements use that label. Specify a unique visible title or inspect the exact element in Pro. No suggestion was requested yet.",
                              "ru": "Эта надпись встречается в нескольких местах. Укажите уникальное название или выберите точный элемент в Pro. Запрос к модели не отправлялся."},
    "copy_target_not_independently_editable": {"en": "This label cannot be changed on its own. Ask for a reviewed Prototype update rather than changing the shared text silently.",
                                                "ru": "Эту надпись нельзя изменить отдельно. Запросите обновление прототипа с проверкой, чтобы общий текст не менялся незаметно."},
    "copy_suggestion_needs_prototype": {"en": "Open a Prototype edition first. A suggestion must refer to an existing label.",
                                        "ru": "Сначала откройте редакцию прототипа. Для предложения нужна существующая надпись."},
    "copy_suggestion_select_chatgpt": {"en": "Select your connected ChatGPT model in Development to request a title suggestion. The Prototype has not changed.",
                                       "ru": "Чтобы получить предложение для надписи, выберите подключённую модель ChatGPT в настройках разработки. Прототип не изменён."},
    "copy_suggestion_no_effect": {"en": "There is no applicable change for the selected label. Clarify what you want the new wording to convey.",
                                  "ru": "Для выбранной надписи нет подходящего изменения. Уточните, что должен передавать новый текст."},
    "copy_suggestion_not_ready": {"en": "The suggestion is not ready to review. The Prototype has not changed.",
                                  "ru": "Предложение не готово к проверке. Прототип не изменён."},
    "copy_refinement_hint": {"en": "Want to use your own wording? Choose Refine, then send “Refinement: your exact text” in this chat.",
                             "ru": "Хотите предложить свой текст? Нажмите «Уточнить» и напишите в этом чате: «Уточнение: ваш точный текст»."},
    "copy_refinement_expected": {"en": "After choosing Refine, write “Refinement:” followed by the exact replacement on one line.",
                                 "ru": "После «Уточнить» напишите «Уточнение:» и точный новый текст в одну строку."},
    "copy_refinement_unavailable": {"en": "There is no current copy proposal to refine here. Select Refine on a current proposal, or start a new request.",
                                    "ru": "Здесь нет актуального предложения для уточнения. Выберите «Уточнить» у текущего предложения или начните новый запрос."},
    "copy_refinement_already_replied": {"en": "You already supplied a replacement. Review it in Pending Actions, or choose Refine again there.",
                                        "ru": "Вы уже предложили новый текст. Проверьте его в ожидающих действиях или снова выберите «Уточнить»."},
    "copy_refinement_answer_too_early": {"en": "This reply arrived before Refine was ready. Send the same replacement again now.",
                                           "ru": "Ответ пришёл до завершения действия «Уточнить». Отправьте тот же текст ещё раз."},
    "copy_refinement_parameters": {"en": "Keep the exact existing variables in braces when refining the tip. Nothing changed.",
                                    "ru": "В уточнении подсказки сохраните те же переменные в фигурных скобках. Прототип не изменён."},
    "activity_order_needs_prototype": {"en": "Open the current Prototype before changing the order of its panels.",
                                        "ru": "Сначала откройте текущую редакцию прототипа, чтобы изменить порядок её панелей."},
    "activity_order_exact_names": {"en": 'Name two existing panels in the same part of one activity. Example: Move panel "Results" before "Notes" in "Review". Nothing has been changed.',
                                    "ru": "Укажите две панели из одной части экрана и его название. Например: Перемести панель «Результаты» перед «Заметки» в «Проверка». Порядок не изменён."},
    "activity_order_names_unavailable": {"en": "This group has unnamed or identical panels in a review language. I could not show an unambiguous change, so the order is unchanged.",
                                          "ru": "На одном из языков у панелей нет названий или они совпадают. Нельзя однозначно показать изменение, поэтому порядок не изменён."},
    "activity_order_exact_review": {"en": "Only the panel order changes. Now: {before}. After: {after}.",
                                     "ru": "Изменится только порядок панелей. Сейчас: {before}. После: {after}."},
    "activity_order_refinement_hint": {"en": 'Want a different order? Choose Refine and tell me which panel to move, for example: Order refinement: "Results" before "Notes". Use names from this review.',
                                       "ru": "Хотите другой порядок? Нажмите «Уточнить» и напишите, какую панель переместить, например: Уточнение порядка: «Результаты» перед «Заметками». Используйте названия из этого предложения."},
    "activity_order_refinement_expected": {"en": 'After choosing Refine, write Order refinement: "Panel to move" before "Panel to keep" on one line.',
                                           "ru": "После «Уточнить» напишите в одну строку: Уточнение порядка: «Перемещаемая панель» перед «Другая панель»."},
    "activity_order_refinement_needs_exact_panels": {"en": "Use two different panel names from one language of the original review. Nothing has been changed.",
                                                     "ru": "Укажите две разные панели из исходного предложения на одном языке. Порядок не изменён."},
    "activity_order_refinement_unavailable": {"en": "There is no current panel order to refine here. Select Refine on a current proposal, or start a new request.",
                                              "ru": "Здесь нет актуального предложения о порядке панелей. Выберите «Уточнить» у текущего предложения или начните новый запрос."},
    "activity_order_refinement_already_replied": {"en": "You already supplied a different order. Review it in Pending Actions, or choose Refine again there.",
                                                  "ru": "Вы уже предложили другой порядок. Проверьте его в ожидающих действиях или снова выберите «Уточнить»."},
    "activity_order_refinement_answer_too_early": {"en": "The reply arrived before Refine was ready. Send it again now.",
                                                   "ru": "Ответ пришёл до завершения действия «Уточнить». Отправьте его ещё раз."},
    "activity_order_suggestion_scope": {"en": 'Name the current activity and choose its primary or supporting panels. Example: Suggest an order for the primary panels in "Review".',
                                          "ru": "Укажите название экрана и группу: основные или дополнительные панели. Например: Предложи порядок основных панелей в «Проверка»."},
    "activity_order_suggestion_too_few": {"en": "There are fewer than two panels in that part. There is no order to propose.",
                                            "ru": "В этой части экрана меньше двух панелей. Предлагать новый порядок не нужно."},
    "activity_order_suggestion_select_chatgpt": {"en": "Select your connected ChatGPT model in Development before asking for a suggested panel order. Nothing changed.",
                                                   "ru": "Чтобы запросить вариант порядка панелей, выберите подключённую модель ChatGPT в настройках разработки. Порядок не изменён."},
    "activity_order_suggestion_not_ready": {"en": "The suggested order is not ready to review. The Prototype has not changed.",
                                              "ru": "Вариант порядка пока не готов к проверке. Прототип не изменён."},
    "activity_order_suggestion_no_effect": {"en": "No applicable order was proposed for those panels. You can describe which panel should come first.",
                                               "ru": "Подходящего нового порядка нет. Можно указать, какую панель вы хотите видеть первой."},
    "activity_advice_exact_request": {"en": 'Name the stage, language and exact replacement. Example: Set the tip for "Review" in English to "Compare before choosing".',
                                       "ru": "Укажите название этапа, язык и точный новый текст. Например: Измени подсказку этапа «Проверка» на русском: «Сравните варианты»."},
    "activity_advice_exact_moment": {"en": "Name one existing stage of the current application using its visible name. The Prototype has not changed.",
                                      "ru": "Укажите видимое название одного этапа текущего приложения. Прототип не изменён."},
    "activity_advice_needs_prototype": {"en": "Open the current Prototype before editing an existing tip.",
                                         "ru": "Сначала откройте текущую редакцию прототипа, чтобы изменить её подсказку."},
    "activity_advice_unavailable": {"en": "There is no independently editable short tip in that language for this stage. Nothing changed.",
                                     "ru": "На этом этапе нет короткой подсказки, которую можно заменить отдельно на выбранном языке. Прототип не изменён."},
    "activity_advice_parameters": {"en": "Keep the exact existing variables in braces. A tip edit cannot add or remove a data binding.",
                                    "ru": "Сохраните те же имена переменных в фигурных скобках. Замена подсказки не добавляет и не убирает данные."},
    "activity_advice_exact_review": {"en": "Only the optional tip changes. Before: {before}. After: {after}. Existing data variables and required guidance stay the same.",
                                      "ru": "Изменится только необязательная подсказка. Сейчас: {before}. После: {after}. Переменные данных и обязательные указания останутся прежними."},
    "activity_advice_keep_placeholders": {"en": "If you refine the wording, keep {names}. The app replaces those placeholders with existing data.",
                                           "ru": "Если уточните текст, сохраните {names}. Приложение подставляет вместо них данные."},
    "activity_advice_suggestion_scope": {"en": 'Name the stage and language. For example: Suggest a shorter tip for "Review" in English.',
                                          "ru": "Укажите название этапа и язык. Например: Предложи короткую подсказку для этапа «Проверка» на русском."},
    "activity_advice_suggestion_select_chatgpt": {"en": "Select your connected ChatGPT model in Development to suggest a new version of this tip.",
                                                  "ru": "Чтобы получить вариант подсказки, выберите подключённую модель ChatGPT в настройках разработки."},
    "activity_advice_suggestion_no_effect": {"en": "No applicable wording was proposed. The existing tip and its variables are unchanged.",
                                             "ru": "Подходящая формулировка не предложена. Подсказка и её переменные не изменились."},
    "activity_advice_suggestion_not_ready": {"en": "The wording proposal is not ready to review. The Prototype has not changed.",
                                              "ru": "Вариант подсказки пока не готов к проверке. Прототип не изменён."},
}


def builder_turn_decision(decision: str, locale: Any = None) -> str:
    return _TURN_DECISIONS[decision][normalize_builder_locale(locale)]


def builder_action_label_ref(command: Any) -> str:
    token = str(command or "").strip()
    return f"builder.action.{token.removeprefix('builder.').replace('.', '_')}"


def builder_action_label(command: Any, *, locale: Any = None, fallback: Any = None) -> str:
    token = str(command or "").strip()
    selected = normalize_builder_locale(locale)
    values = _ACTION_LABELS.get(token) or {}
    return str(
        values.get(selected)
        or values.get(BUILDER_SURFACE_DEFAULT_LOCALE)
        or fallback
        or token
    ).strip()


def builder_surface_locale_context(locale: Any = None) -> dict[str, Any]:
    selected = normalize_builder_locale(locale)
    return {
        "locale": selected,
        "default_locale": BUILDER_SURFACE_DEFAULT_LOCALE,
        "fallback_chain": list(dict.fromkeys((selected, BUILDER_SURFACE_DEFAULT_LOCALE))),
        "catalog": "builder.surface",
        "catalog_version": BUILDER_SURFACE_CATALOG_VERSION,
    }


def builder_input_prompt(command: Any, *, locale: Any = None) -> str:
    token = str(command or "").strip()
    selected = normalize_builder_locale(locale)
    values = _INPUT_PROMPTS.get(token) or {}
    return str(
        values.get(selected)
        or values.get(BUILDER_SURFACE_DEFAULT_LOCALE)
        or token
    ).strip()


def localize_builder_explanation(
    explanation: Mapping[str, Any],
    *,
    locale: Any = None,
) -> str:
    selected = normalize_builder_locale(locale)
    state = str(explanation.get("state") or "ready")
    change_ref = str(explanation.get("change_ref") or "").removeprefix("change:")
    blockers = [
        str(item.get("reason_code") or "blocked")
        for item in explanation.get("blockers") or []
        if isinstance(item, Mapping)
    ]
    commands = [
        builder_action_label(f"builder.{str(item)}", locale=selected, fallback=item)
        if not str(item).startswith("builder.")
        else builder_action_label(item, locale=selected)
        for item in explanation.get("next_commands") or []
    ]
    if selected == "ru":
        if state == "published":
            title = str(explanation.get("project_title") or "Проект")
            version = str(explanation.get("published_version") or "текущая")
            placement = explanation.get("placement") if isinstance(explanation.get("placement"), Mapping) else {}
            target = placement.get("target") if isinstance(placement.get("target"), Mapping) else {}
            webspace = str(target.get("webspace_id") or "").strip()
            installed = bool(explanation.get("installed"))
            lines = [f"Версия {version} проекта «{title}» опубликована в stable."]
            lines.append("Установлена в Workspace." if installed else "Установка в Workspace не подтверждена.")
            lines.append(
                f"Размещена в Webspace {webspace}."
                if webspace
                else "Пока не размещена в Webspace."
            )
            return "\n".join(lines)
        summary = (
            f"Изменение {change_ref} находится в состоянии {state}."
            if change_ref
            else "Активного изменения нет. Опишите требуемое изменение."
        )
        reason = "; ".join(blockers[:3]) if blockers else "Активных блокировок нет."
        next_step = ", ".join(commands[:4]) if commands else "ожидать ввода или открыть процесс"
        return f"{summary} Причина: {reason} Далее: {next_step}."
    # Preserve the established English compact projection byte-for-byte.  It
    # is already the canonical diagnostic representation used by API clients.
    return str(explanation.get("text") or "No active Change.")


__all__ = [
    "BUILDER_SURFACE_CATALOG_VERSION",
    "BUILDER_SURFACE_DEFAULT_LOCALE",
    "BUILDER_SURFACE_LOCALES",
    "builder_action_label",
    "builder_action_label_ref",
    "builder_input_prompt",
    "builder_surface_locale_context",
    "localize_builder_explanation",
    "normalize_builder_locale",
]
