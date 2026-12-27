"""One wire-independent action per Mission matrix row, including mixed surfaces."""

from enum import StrEnum, unique


@unique
class MissionAction(StrEnum):
    ROOT = "root"
    HOME = "home"
    PROFILE_PHOTO = "profile-photo"
    REPORT = "report"
    MISSIONS = "missions"
    INVITATIONS = "invitations"
    CREATE = "create"
    DETAIL = "detail"
    RENAME = "rename"
    JOIN = "join"
    DECLINE = "decline"
    LEAVE = "leave"
    UPDATE = "update"
    LEGACY_TASK = "legacy-task"
    ACTIONS = "actions"
    APPROVE_TASK = "approve-task"
    REJECT_TASK = "reject-task"
    PLAN = "plan"
    SETTINGS = "settings"
    LINK = "link"
    INVITE = "invite"
    REMOVE = "remove"
    CANCEL = "cancel"
    FINISH = "finish"
    ASK_FINISH = "ask-finish"
    REOPEN_PROJECT = "reopen-project"
    DELETE = "delete"
    CHAT_OPEN = "chat-open"
    CHAT = "chat"
    CHAT_SEND = "chat-send"
    CHAT_DELETE = "chat-delete"
    PROMOTE = "promote"
    RELEASE = "release"
    LINKED = "linked"
    CREATE_STEP = "create-step"
    EDIT_STEP = "edit-step"
    DELETE_STEP = "delete-step"
    ASK = "ask"
    RESPOND = "respond"
    SUGGEST = "suggest"
    COMPLETE = "complete"
    REOPEN_STEP = "reopen-step"
    SECOND_LOOK = "second-look"
    CONFIRM = "confirm"
    QUESTION = "question"
    KEEP = "keep"
    CREATE_MILESTONE = "create-milestone"
    EDIT_MILESTONE = "edit-milestone"
    DELETE_MILESTONE = "delete-milestone"
    DEPENDENCY = "dependency"
    UNLINK = "unlink"
    NOTES = "notes"
    ADD_NOTE = "add-note"
    EDIT_NOTE = "edit-note"
    DELETE_NOTE = "delete-note"
    PHOTO = "photo"
    PREPS = "preps"
    START = "start"
    STOP = "stop"
    CHOOSE = "choose"
    DRAFTS = "drafts"
    DRAFT = "draft"
    EDIT_DRAFT = "edit-draft"
    DELETE_DRAFT = "delete-draft"
    PUBLISH = "publish"
    PROPOSALS = "proposals"
    FILTERED = "filtered"
    APPROVE = "approve"
    REJECT = "reject"
    NBHD_NEIGHBORHOOD_CONTEXT = "nbhd_neighborhood_context"
    NBHD_PROPOSE_LESSON_SHARE = "nbhd_propose_lesson_share"
    NBHD_MISSION_CONTEXT = "nbhd_mission_context"
    NBHD_PROPOSE_MISSION_TASK = "nbhd_propose_mission_task"
    NBHD_PROJECT_CONTEXT = "nbhd_project_context"
    NBHD_PROJECT_DRAFT = "nbhd_project_draft"
    NBHD_PROJECT_PROPOSE_CHANGE = "nbhd_project_propose_change"
    NBHD_STEP_PREP_NEXT = "nbhd_step_prep_next"
    NBHD_STEP_PREP_UPDATE_NEXT = "nbhd_step_prep_update_next"
    NBHD_STEP_PREP_SAVE = "nbhd_step_prep_save"
    NBHD_STEP_PREP_REPORT = "nbhd_step_prep_report"
    NBHD_SEND_TO_USER = "nbhd_send_to_user"
    SHAPE = "shape"
    SEND = "send"
    FEED = "feed"
    REPLAY = "replay"
    POLL = "poll"
    THREAD = "thread"
    HORIZONS = "horizons"
    TASKS = "tasks"
    NEW_TASK = "new-task"
    TASK = "task"
    EDIT_TASK = "edit-task"
    DELETE_TASK = "delete-task"
    COMPLETE_TASK = "complete-task"
    REOPEN_TASK = "reopen-task"
    NBHD_TASK_LIST = "nbhd_task_list"
    NBHD_TASK_CREATE = "nbhd_task_create"
    NBHD_TASK_GET = "nbhd_task_get"
    NBHD_TASK_UPDATE = "nbhd_task_update"
    NBHD_TASK_DELETE = "nbhd_task_delete"
    NBHD_TASK_COMPLETE = "nbhd_task_complete"
    NBHD_TASK_SKIP = "nbhd_task_skip"
    NBHD_TASK_DEFER = "nbhd_task_defer"


A = MissionAction

OWNER_ACTIONS = {
    A.RENAME: "Only a project owner can edit it.",
    A.INVITE: "Only a project owner can add people.",
    A.REMOVE: "Only a project owner can manage people.",
    A.CANCEL: "Only a project owner can manage people.",
    A.FINISH: "Only a project owner can finish or reopen it.",
    A.REOPEN_PROJECT: "Only a project owner can finish or reopen it.",
    A.DELETE: "Only a project owner can delete it.",
    A.PROMOTE: "Only a project owner can change who looks after it.",
}

STEP_ACTIONS = {
    A.EDIT_STEP,
    A.DELETE_STEP,
    A.ASK,
    A.RESPOND,
    A.SUGGEST,
    A.COMPLETE,
    A.REOPEN_STEP,
    A.SECOND_LOOK,
    A.CONFIRM,
    A.QUESTION,
    A.KEEP,
    A.NOTES,
    A.ADD_NOTE,
    A.START,
    A.STOP,
    A.CHOOSE,
}

TASK_ACTIONS = {
    A.TASKS,
    A.NEW_TASK,
    A.TASK,
    A.EDIT_TASK,
    A.DELETE_TASK,
    A.COMPLETE_TASK,
    A.REOPEN_TASK,
    A.NBHD_TASK_LIST,
    A.NBHD_TASK_CREATE,
    A.NBHD_TASK_GET,
    A.NBHD_TASK_UPDATE,
    A.NBHD_TASK_DELETE,
    A.NBHD_TASK_COMPLETE,
    A.NBHD_TASK_SKIP,
    A.NBHD_TASK_DEFER,
}

# These surfaces never require membership just to open. Project references
# within them are resolved separately, using the same active membership scope.
MIXED_ACTIONS = {
    A.ROOT,
    A.SHAPE,
    A.SEND,
    A.REPLAY,
    A.POLL,
    A.THREAD,
    A.FEED,
    A.NBHD_NEIGHBORHOOD_CONTEXT,
    A.NBHD_PROPOSE_LESSON_SHARE,
    A.NBHD_SEND_TO_USER,
}

CHAT_ACTIONS = {A.CHAT_OPEN, A.CHAT, A.CHAT_SEND, A.CHAT_DELETE}

PROJECT_READS = {A.DETAIL, A.PLAN, A.NOTES, A.PHOTO, A.CHAT}
FINISHED_ACTIONS = PROJECT_READS | {
    A.CHAT_OPEN,
    A.CHAT_DELETE,
    A.SETTINGS,
    A.LINK,
    A.DELETE,
    A.REOPEN_PROJECT,
    A.LEAVE,
    A.DECLINE,
    A.EDIT_NOTE,
    A.DELETE_NOTE,
    A.REPORT,
    A.REJECT_TASK,
    A.REJECT,
    A.STOP,
    A.CHOOSE,
}
