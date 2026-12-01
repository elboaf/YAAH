package com.yaah.client.model

data class HostInfo(
    val instance_id: String? = null,
    val host_id: String? = null,
    val os: String? = null,
    // The live backend sends `protocol` (an int) but not `protocol_version`.
    @com.google.gson.annotations.SerializedName("protocol")
    val protocol_version: Int = 0,
    // Not sent by the backend today; nullable so an absent key cannot crash.
    val auth_required: Boolean? = null,
    val display_name: String? = null
)

data class ConversationItem(
    val id: Int,
    val title: String? = null,
    val workspace: String?,
    val created_at: String?,
    val updated_at: String?,
    val chat_type: String?,
    val model: String?,
    val effort: String?,
    val revision: String?,
    val cost_spent: Double? = null,
    val completion_tokens_total: Int? = null
)

/**
 * The conversation half of a remote snapshot. The backend nests the whole
 * conversation row under a "conversation" key, so this mirrors those columns.
 * All fields are nullable: the remote row omits some (e.g. running_agent).
 */
data class ConvInfo(
    val id: Int? = null,
    val conversation_id: Int? = null,
    val title: String? = null,
    val workspace: String? = null,
    val workspace_id: String? = null,
    val chat_type: String? = null,
    val model: String? = null,
    val effort: String? = null,
    val subagent_model: String? = null,
    val revision: String? = null,
    val running_agent: Boolean? = null,
    val running_agent_pid: Int? = null,
    val running_agent_task: String? = null
)

/** Remote snapshot: {"conversation": {...}, "messages": [...], "revision": "..."}. */
data class RemoteSnapshot(
    val conversation: ConvInfo,
    val messages: List<MessageItem>,
    val revision: String? = null
)

/** {"providers": {name: {models: [...]|error}}, "active_provider", "model"}. */
data class AvailableModels(
    val providers: Map<String, ProviderModels> = emptyMap(),
    val active_provider: String? = null,
    val model: String? = null
)

data class ProviderModels(
    val models: List<String> = emptyList(),
    val error: String? = null
)

/** A selectable model, "provider::model_id", grouped under its provider. */
data class ModelOption(val provider: String, val id: String) {
    val key: String get() = "$provider::$id"
    override fun equals(other: Any?): Boolean =
        other is ModelOption && other.provider == provider && other.id == id
    override fun hashCode(): Int = 31 * provider.hashCode() + id.hashCode()
}

/** A single tool call. The backend stores it in two shapes: assistant messages
 * nest the name/arguments under `function`, while tool-result messages put
 * `name` at the top level with no `function`. Both parse here; use
 * [toolName]/[toolArguments] to read the effective value regardless of shape. */
data class ToolCallItem(
    val id: String? = null,
    val type: String? = null,
    val name: String? = null,
    val function: FunctionCallItem? = null
) {
    /** Tool name across both backend storage shapes. */
    val toolName: String get() = function?.name ?: name ?: "tool"
    /** Arguments across both shapes (null for tool-result messages, which
     * carry only the name). */
    val toolArguments: String? get() = function?.arguments
}

data class FunctionCallItem(
    val name: String? = null,
    val arguments: String? = null
)

data class MessageItem(
    // The backend's message row key is `id` (messages.id, e.g. 292230). It
    // never sends a `message_id` key, so a plain field of that name was always
    // 0, and every row got the same LazyColumn key ("m_0") -> crash. Map the
    // real key here so each message has a stable, unique identity.
    @com.google.gson.annotations.SerializedName("id")
    val message_id: Long,
    // Nullable on purpose: Gson fills data classes WITHOUT the Kotlin
    // constructor, so a missing or null JSON key leaves a "non-null" field
    // really null at runtime, and the first use throws. Read these through
    // the safe accessors.
    val role: String? = null,
    val content: String? = null,
    val created_at: String? = null,
    val tool_calls: List<ToolCallItem>? = null
) {
    val safeRole: String get() = role ?: ""
    val safeContent: String get() = content ?: ""
}

/** One row of the desktop's workspace registry (GET api/workspaces/local).
 *  `path` is null for the Default pseudo-workspace (no folder). */
data class WorkspaceRow(
    val id: Long? = null,
    val path: String? = null,
    val name: String? = null
)

// ---- Thin-client host surface (#842) ---------------------------------------

/** Body of POST api/remote/host/conversations. A null workspace is the
 *  desktop's Default pseudo-workspace (no folder). */
data class NewConversationRequest(
    val title: String = "New chat",
    val workspace: String? = null,
    val model: String = "",
    val effort: String = ""
)

/** {"id": 12} from the create route. */
data class CreatedConversation(val id: Int)

/** Body of POST api/remote/host/conversations/{id}/turns. An empty
 *  model_override uses the chat's own pinned model on the desktop. */
data class HostTurnRequest(
    val message: String,
    val model_override: String = ""
)

/** {"running": [12, 40]} from GET api/remote/host/running. */
data class HostRunning(val running: List<Int> = emptyList())

/** One parsed NDJSON line of a host turn stream. The desktop emits the same
 *  events to its own window; the phone reads only the fields it shows. */
data class TurnEvent(
    val type: String,
    val text: String? = null,
    val message: String? = null,
    val kind: String? = null
) {
    /** The error text when this event is a failure the user must see. */
    val errorText: String? get() = if (type == "error") (message ?: text ?: "The run failed.") else null
    val isDone: Boolean get() = type == "done"
}