package com.yaah.client.ui.screens

import android.util.Log
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Send
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.yaah.client.api.TurnOutcome
import com.yaah.client.api.YaahClient
import com.yaah.client.api.streamTurn
import com.yaah.client.model.*
import com.yaah.client.util.Store
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

private const val POLL_INTERVAL_MS = 5_000L
private const val RUNNING_POLL_MS = 2_000L

/** One row of the transcript: a stored message, or a live note from the
 *  desktop's turn stream (streamed text, an error, a tool name). */
sealed class TranscriptRow {
    abstract val key: String

    data class Stored(val message: MessageItem) : TranscriptRow() {
        override val key: String get() = "m_${message.message_id}"
    }

    data class Live(val id: Int, val kind: String, val text: String) : TranscriptRow() {
        override val key: String get() = "live_$id"
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConversationDetailScreen(
    scope: CoroutineScope,
    convId: String,
    workspaceId: String = "",
    host: HostEntry,
    onBack: () -> Unit
) {
    val convNum = convId.toIntOrNull() ?: -1
    var workspace by remember { mutableStateOf(workspaceId) }
    var details by remember { mutableStateOf<RemoteSnapshot?>(null) }
    var loading by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf<String?>(null) }
    // Duplicate-send guard: a send request is in flight, so a second tap is
    // ignored. Reset once the stream starts (the run is then live and the
    // button acts as Stop, not Send).
    var sending by remember { mutableStateOf(false) }
    // True while a cancel request is in flight, so the button shows progress
    // and cannot be tapped twice.
    var canceling by remember { mutableStateOf(false) }
    var running by remember { mutableStateOf(false) }
    var input by remember { mutableStateOf("") }
    val listState = rememberLazyListState()
    // Rows the desktop streams while a turn is live. Cleared when the stored
    // transcript catches up (the desktop saves each message when it ends).
    var liveRows by remember { mutableStateOf<List<TranscriptRow.Live>>(emptyList()) }
    var lastError by remember { mutableStateOf<String?>(null) }
    var liveId by remember { mutableStateOf(0) }
    // The `kind` of the last streamed event, so the send handler can restore
    // the draft after a completed stream that actually refused the turn
    // (claim_refused or busy). The completed outcome carries no kind.
    var streamedKind by remember { mutableStateOf<String?>(null) }
    // Number of stored messages before the current send. Any stored message
    // saved during the stream is a duplicate of a live row, so buildRows drops
    // those while the live rows are still displayed.
    var preStreamStoredCount by remember { mutableStateOf(0) }

    // The model chosen for this conversation. Start from what was persisted
    // last session; once a snapshot loads, fall back to the server's model so
    // the switcher reflects the chat's actual model when none was chosen.
    val context = LocalContext.current
    var model by remember {
        mutableStateOf(Store.loadModel(context, convId))
    }
    var availableModels by remember { mutableStateOf<List<ModelOption>>(emptyList()) }
    var modelsLoaded by remember { mutableStateOf(false) }
    var showModelDialog by remember { mutableStateOf(false) }

    // Load the selectable model list once (provider -> models).
    LaunchedEffect(Unit) {
        val resp = try {
            withContext(Dispatchers.IO) {
                YaahClient(host.baseUrl, host.passphrase).getService().getAvailableModels()
            }
        } catch (e: Exception) {
            Log.e("YaahClient", "Failed to load models: ${e.message}")
            null
        }
        val opts = resp?.body()?.toOptions()
        if (!opts.isNullOrEmpty()) {
            availableModels = opts
            modelsLoaded = true
        }
    }

    // Live refresh: poll the snapshot so new agent messages appear
    // automatically. Runs while this screen is in the composition; stops on
    // error so the user can Retry. Keyed on convId+host so reconnecting restarts it.
    LaunchedEffect(convId, host) {
        error = null
        while (true) {
            val snap = fetchSnapshot(host, convId)
            if (snap == null) {
                error = "Failed to load conversation"
                break
            }
            details = snap
            snap.conversation.workspace?.let { workspace = it }
            // Adopt the server model when the user hasn't chosen one yet.
            if (model == null) model = snap.conversation.model
            loading = false
            delay(POLL_INTERVAL_MS)
        }
    }

    // Poll the desktop for its live runs (by local conversation id) so the
    // send control flips to a stop control while a turn is live. This also
    // sees runs started from the desktop window itself.
    LaunchedEffect(convId, host) {
        while (true) {
            if (convNum > 0) {
                try {
                    val resp = withContext(Dispatchers.IO) {
                        YaahClient(host.baseUrl, host.passphrase).getService().hostRunning()
                    }
                    running = resp.body()?.running?.contains(convNum) ?: false
                } catch (e: Exception) {
                    Log.e("YaahClient", "Failed to load running state: ${e.message}")
                }
            }
            delay(RUNNING_POLL_MS)
        }
    }

    // Whether the reader is pinned to the bottom of the transcript. True when
    // the last visible row is the last row. Read from the last layout.
    val atBottom by remember(listState) {
        derivedStateOf {
            val info = listState.layoutInfo
            info.totalItemsCount > 0 &&
                info.visibleItemsInfo.lastOrNull()?.index == info.totalItemsCount - 1
        }
    }
    // Whether the transcript has ever loaded, so the first load can always
    // land on the newest message even though the reader starts at the top.
    var hasLoaded by remember { mutableStateOf(false) }

    // Auto-scroll to the newest message whenever the transcript GROWS: a new
    // message arrives, or the desktop streams new output. On first load this
    // lands the view on the newest message. Later updates follow the bottom
    // only when the reader is already at the bottom, so reading older
    // messages is never yanked back down.
    val rows = remember(details, liveRows) { buildRows(details?.messages, liveRows, preStreamStoredCount) }
    LaunchedEffect(rows.size) {
        if (rows.isEmpty()) return@LaunchedEffect
        val target = rows.lastIndex
        val isInitialLoad = !hasLoaded
        hasLoaded = true
        if (!isInitialLoad && !atBottom) return@LaunchedEffect
        // Step 1: bring the newest row into the measured window. This needs
        // no prior layout: it asks the list to place that index at the top.
        var attempts = 0
        while (attempts++ < 50) {
            try {
                listState.scrollToItem(target)
                break
            } catch (e: Exception) {
                delay(20)
            }
        }
        // Step 2: the newest row is now at the TOP of the view. For a chat
        // the view must show the BOTTOM of the transcript. Scroll forward by
        // the newest row's measured height; the list stops at its true end,
        // which is exactly the bottom when the last row is shorter than the
        // view. (Older rows above keep their position, so history is intact.)
        attempts = 0
        while (attempts++ < 50) {
            val info = listState.layoutInfo
            val last = info.visibleItemsInfo.lastOrNull { it.index == target }
            if (last != null) {
                // Re-request with the offset so the list clamps at its end.
                listState.scrollToItem(target, last.size)
                break
            }
            delay(20)
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(details?.conversation?.title ?: "Loading...") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.Default.ArrowBack, "Back")
                    }
                }
            )
        }
    ) { padding ->
        if (loading) {
            Box(
                modifier = Modifier.fillMaxSize().padding(padding),
                contentAlignment = Alignment.Center
            ) {
                CircularProgressIndicator()
            }
        } else if (error != null) {
            Column(
                modifier = Modifier.fillMaxSize().padding(padding).padding(16.dp),
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                Text("Error: $error")
                Spacer(modifier = Modifier.height(16.dp))
                Button(onClick = {
                    scope.launch {
                        val snap = fetchSnapshot(host, convId)
                        if (snap != null) {
                            details = snap
                            snap.conversation.workspace?.let { workspace = it }
                            if (model == null) model = snap.conversation.model
                            loading = false
                            error = null
                        }
                    }
                }) {
                    Text("Retry")
                }
            }
        } else {
            Column(modifier = Modifier.fillMaxSize().padding(padding)) {
                // Model banner: shows the chat's model and opens the picker.
                if (details != null) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .background(MaterialTheme.colorScheme.surfaceVariant)
                            .padding(horizontal = 8.dp, vertical = 4.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        ModelSelectorChip(
                            model = model,
                            enabled = modelsLoaded,
                            onClick = { showModelDialog = true }
                        )
                        Spacer(modifier = Modifier.width(8.dp))
                        Text(
                            "Switching applies to your next message.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier = Modifier.weight(1f),
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }

                // Messages area. state = listState is what lets the scroll
                // commands above reach the list the user sees.
                LazyColumn(
                    state = listState,
                    modifier = Modifier.weight(1f),
                    contentPadding = PaddingValues(8.dp)
                ) {
                    itemsIndexed(rows, key = { _, row -> row.key }) { _, row ->
                        when (row) {
                            is TranscriptRow.Stored ->
                                FormattedMessageBubble(row.message, isUser = row.message.safeRole == "user")
                            is TranscriptRow.Live ->
                                LiveRow(row)
                        }
                        Spacer(modifier = Modifier.height(4.dp))
                    }
                }

                // Composer bar
                Surface(
                    modifier = Modifier.fillMaxWidth(),
                    color = MaterialTheme.colorScheme.surfaceVariant,
                    tonalElevation = 2.dp
                ) {
                    Row(
                        modifier = Modifier
                            .padding(horizontal = 8.dp, vertical = 4.dp)
                            .fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        TextField(
                            value = input,
                            onValueChange = { input = it },
                            modifier = Modifier.weight(1f),
                            placeholder = { Text("Send message...") },
                            singleLine = true,
                            trailingIcon = {
                                IconButton(
                                    onClick = {
                                        if (running) {
                                            // A turn is live: stop it on the desktop.
                                            canceling = true
                                            scope.launch {
                                                try {
                                                    val resp = withContext(Dispatchers.IO) {
                                                        YaahClient(host.baseUrl, host.passphrase)
                                                            .getService().cancelHostTurn(convNum)
                                                    }
                                                    if (!resp.isSuccessful) {
                                                        lastError = "Failed to stop the run (HTTP ${resp.code()})."
                                                    }
                                                } catch (e: Exception) {
                                                    Log.e("YaahClient", "Failed to cancel turn: ${e.message}")
                                                    lastError = "Failed to stop the run: ${e.message}"
                                                } finally {
                                                    canceling = false
                                                }
                                            }
                                            return@IconButton
                                        }
                                        if (input.isBlank()) return@IconButton
                                        val msg = input
                                        input = ""
                                        sending = true
                                        // Count stored messages now so
                                        // buildRows can drop any that the
                                        // stream saves (duplicates of the
                                        // live rows it is showing).
                                        preStreamStoredCount = details?.messages?.size ?: 0
                                        streamedKind = null
                                        lastError = null
                                        liveRows = emptyList()
                                        scope.launch {
                                            try {
                                                val service = YaahClient(host.baseUrl, host.passphrase).getService()
                                                when (val o = streamTurn(
                                                    service, convNum, msg, model
                                                ) { ev ->
                                                    // This callback runs on the IO thread. Write the
                                                    // Compose state on the main thread.
                                                    scope.launch {
                                                        // Each event reaches the screen as the desktop writes it.
                                                        streamedKind = ev.kind
                                                        if (ev.type == "text" && !ev.text.isNullOrEmpty()) {
                                                            // The desktop streams text as incremental deltas.
                                                            // Append each to the current text row (same id,
                                                            // so its key stays stable); start a new row only
                                                            // after a different kind, such as a tool row.
                                                            // A whitespace-only delta is real content here:
                                                            // dropping a " " would eat the word boundary.
                                                            val last = liveRows.lastOrNull()
                                                            liveRows = if (last != null && last.kind == "text") {
                                                                liveRows.dropLast(1) +
                                                                    last.copy(text = last.text + ev.text)
                                                            } else {
                                                                liveRows + TranscriptRow.Live(
                                                                    ++liveId, "text", ev.text
                                                                )
                                                            }
                                                        } else if (ev.type == "tool_start") {
                                                            liveRows = liveRows + TranscriptRow.Live(
                                                                ++liveId, "tool", "Running a tool..."
                                                            )
                                                        } else if (ev.type == "error") {
                                                            lastError = ev.message ?: "The run failed."
                                                        } else if (ev.type == "title" && !ev.text.isNullOrBlank()) {
                                                            // The desktop names the chat after its first
                                                            // successful turn. Show it at once; the next
                                                            // snapshot poll carries the same value.
                                                            details = details?.copy(
                                                                conversation = details!!.conversation.copy(title = ev.text)
                                                            )
                                                        }
                                                    }
                                                }) {
                                                    is TurnOutcome.Completed -> {
                                                        if (o.errors.isNotEmpty()) lastError = o.errors.last()
                                                        // A completed stream can still have
                                                        // refused the turn after the 200
                                                        // stream started (claim_refused or
                                                        // busy). The message was not used,
                                                        // so restore the draft — but only
                                                        // if the composer is still empty;
                                                        // a newer draft typed in the
                                                        // meantime wins.
                                                        if (streamedKind == "claim_refused" || streamedKind == "busy") {
                                                            if (input.isBlank()) input = msg
                                                        }
                                                        // One immediate reload: the desktop has saved
                                                        // the messages when the stream ended.
                                                        fetchSnapshot(host, convId)?.let {
                                                            details = it
                                                            it.conversation.workspace?.let { w -> workspace = w }
                                                        }
                                                    }
                                                    is TurnOutcome.Refused -> {
                                                        lastError = when (o.status) {
                                                            409 -> "The desktop says this chat is already running. Wait for it to finish, then send again."
                                                            404 -> "The desktop does not know this conversation any more."
                                                            401 -> "The desktop refused the passphrase."
                                                            0 -> "Could not reach the desktop: ${o.detail}"
                                                            else -> "The desktop refused the message (HTTP ${o.status}): ${o.detail}"
                                                        }
                                                        // A refused turn did not use the message. Put it
                                                        // back so the user does not lose it — but only
                                                        // if the composer is still empty; a newer draft
                                                        // typed in the meantime wins.
                                                        if (input.isBlank()) input = msg
                                                    }
                                                }
                                            } catch (e: Exception) {
                                                Log.e("YaahClient", "Failed to send message: ${e.message}")
                                                lastError = "Failed to send: ${e.message}"
                                                input = msg
                                            } finally {
                                                sending = false
                                                liveRows = emptyList()
                                                // The stream is over and the
                                                // snapshot has caught up, so
                                                // stop holding back stored
                                                // messages.
                                                preStreamStoredCount = 0
                                            }
                                        }
                                    },
                                    enabled = if (running) !(sending || canceling) else input.isNotBlank() && !sending
                                ) {
                                    when {
                                        sending || canceling -> CircularProgressIndicator(
                                            modifier = Modifier.size(20.dp),
                                            strokeWidth = 2.dp
                                        )
                                        running -> Icon(Icons.Default.Close, "Stop run")
                                        else -> Icon(Icons.Default.Send, "Send")
                                    }
                                }
                            }
                        )
                    }
                }

                // A failure is never silent: it shows under the composer until
                // the next send clears it.
                if (lastError != null) {
                    Text(
                        text = lastError!!,
                        color = MaterialTheme.colorScheme.error,
                        style = MaterialTheme.typography.bodySmall,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 12.dp, vertical = 4.dp)
                    )
                }
            }
        }
    }

    if (showModelDialog) {
        ModelSelectorDialog(
            models = availableModels,
            selected = model,
            onSelected = { chosen ->
                model = chosen
                Store.saveModel(context, convId, chosen)
                showModelDialog = false
            },
            onDismiss = { showModelDialog = false }
        )
    }
}

/** One stored message, then any live rows the desktop is streaming. While a
 *  turn is live, stored messages saved during the stream (the newest ones,
 *  indices at or after [preStreamStoredCount]) are duplicates of the live
 *  rows already shown, so they are held back until the live rows clear and
 *  the snapshot catches up. */
private fun buildRows(
    messages: List<MessageItem>?,
    live: List<TranscriptRow.Live>,
    preStreamStoredCount: Int = 0
): List<TranscriptRow> {
    val stored = messages?.map { TranscriptRow.Stored(it) } ?: emptyList()
    // While live rows are displayed, hold back the stored messages saved
    // during the current stream (the newest ones, indices at or after
    // preStreamStoredCount) — they are duplicates the snapshot will replace.
    // Exception: a user message saved at turn start has no live counterpart
    // (liveRows only carries assistant text and tool notices), so it must
    // stay visible. Keep every stored row up to and including the newest
    // user message; hold back only the rows after it (assistant/system rows
    // the stream is showing live).
    val liveNow = live.isNotEmpty()
    val keptStored = if (liveNow && preStreamStoredCount in 0..stored.size) {
        val lastUser = stored.indexOfLast { it.message.safeRole == "user" }
        if (lastUser >= preStreamStoredCount) {
            // The sent message is persisted: show through it, suppress only
            // the rows after it.
            stored.take(lastUser + 1)
        } else {
            stored.take(preStreamStoredCount)
        }
    } else {
        stored
    }
    return if (live.isEmpty()) keptStored else keptStored + live
}

/** A row the desktop streamed while the turn is live. */
@Composable
private fun LiveRow(row: TranscriptRow.Live) {
    val isText = row.kind == "text"
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 8.dp, vertical = 2.dp),
        colors = CardDefaults.cardColors(
            containerColor = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.6f)
        )
    ) {
        Text(
            text = if (isText) row.text else "⚙ ${row.text}",
            style = if (isText) MaterialTheme.typography.bodyMedium else MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
            modifier = Modifier.padding(10.dp)
        )
    }
}

/** Fetch a conversation snapshot, or null if the request failed. */
suspend fun fetchSnapshot(host: HostEntry, convId: String): RemoteSnapshot? {
    try {
        val client = YaahClient(host.baseUrl, host.passphrase)
        val response = withContext(Dispatchers.IO) {
            client.getService().getConversationSnapshot(convId)
        }
        return if (response.isSuccessful && response.body() != null) response.body() else null
    } catch (e: Exception) {
        Log.e("YaahClient", "Failed to load conversation: ${e.message}")
        return null
    }
}

@Composable
fun FormattedMessageBubble(msg: com.yaah.client.model.MessageItem, isUser: Boolean) {
    val bg = if (isUser) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.surface
    val text = if (isUser) MaterialTheme.colorScheme.onPrimary else MaterialTheme.colorScheme.onSurface

    // System rows are machine lines, never agent messages (same rule as the
    // desktop MessageView): the loop writes role='system' for the run's file
    // summary and for failure markers. Before this, the file summary showed
    // on the phone as a raw JSON bubble labelled "Agent".
    if (msg.safeRole == "system") {
        val content = msg.safeContent
        val fileChanges = parseFileChanges(content)
        if (fileChanges != null) {
            FileChangesRow(fileChanges)
        } else if (content.isNotBlank()) {
            MachineLine(content)
        }
        return
    }

    // Structured tool calls render as compact chips; tapping one inspects its
    // arguments, instead of dumping them as a big blob of text.
    val toolCalls = msg.tool_calls
    // Chips render on the assistant's tool *calls* (which carry the arguments);
    // tool-result messages show their result text instead, avoiding duplicate chips.
    if (msg.safeRole == "assistant" && !toolCalls.isNullOrEmpty()) {
        var selectedTool by remember { mutableStateOf<com.yaah.client.model.ToolCallItem?>(null) }
        ToolCallChips(toolCalls = toolCalls, onClick = { selectedTool = it })
        if (selectedTool != null) {
            val tc = selectedTool!!
            AlertDialog(
                onDismissRequest = { selectedTool = null },
                title = {
                    Text(
                        "Tool call: ${tc.toolName}",
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                },
                text = {
                    val args = formatToolArguments(tc.toolArguments)
                    if (args.isEmpty()) {
                        Text("(no arguments)", style = MaterialTheme.typography.bodySmall)
                    } else {
                        Text(args, fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace, style = MaterialTheme.typography.bodySmall)
                    }
                },
                confirmButton = {
                    TextButton(onClick = { selectedTool = null }) { Text("Close") }
                }
            )
        }
        if (msg.safeContent.isNotBlank()) {
            Spacer(modifier = Modifier.height(4.dp))
            ContentBubble(msg.safeContent, bg, text, isUser)
        }
    } else if (msg.safeRole == "tool") {
        // A tool-result message carries its raw output as `content`. Fold it
        // into a single compact row instead of rendering the raw JSON/blob as
        // a full bubble: a labeled header with a one-line preview, expandable
        // to the full result on tap.
        ToolResultRow(msg.safeContent)
    } else {
        ContentBubble(msg.safeContent, bg, text, isUser)
    }
}

/** The run's net file changes, as the loop stores them: a system row whose
 *  content is `{"file_changes": {files, added, deleted, commit, ...}}`. */
internal data class FileChangesSummary(
    val files: List<String>,
    val added: Int,
    val deleted: Int,
    val commit: String?
)

/** Parse a system row's content as a file-change summary, or null when the
 *  row is something else (a failure marker, for example). Mirrors the
 *  desktop rule: JSON object with a truthy `file_changes` object. */
internal fun parseFileChanges(content: String): FileChangesSummary? {
    return try {
        val obj = org.json.JSONObject(content.trim())
        val fc = obj.optJSONObject("file_changes") ?: return null
        val files = mutableListOf<String>()
        fc.optJSONArray("files")?.let { arr ->
            for (i in 0 until arr.length()) {
                arr.optJSONObject(i)?.optString("path", "")?.takeIf { it.isNotBlank() }?.let { files += it }
            }
        }
        FileChangesSummary(
            files = files,
            added = fc.optInt("added", 0),
            deleted = fc.optInt("deleted", 0),
            commit = fc.optString("commit", "").ifBlank { null }
        )
    } catch (e: Exception) {
        null
    }
}

/** Compact, collapsible file-change summary for one run (files, +/- counts,
 *  commit). Same information as the desktop's FileChangesSummary, sized for
 *  a phone. */
@Composable
private fun FileChangesRow(summary: FileChangesSummary) {
    var expanded by remember { mutableStateOf(false) }
    val label = buildString {
        append("${summary.files.size} file")
        if (summary.files.size != 1) append("s")
        append(" changed")
        if (summary.added > 0 || summary.deleted > 0) append("  +${summary.added} −${summary.deleted}")
    }
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 8.dp, vertical = 2.dp)
            .clickable { expanded = !expanded },
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.4f))
    ) {
        Column(modifier = Modifier.padding(10.dp)) {
            Text(
                text = (if (expanded) "▾ " else "▸ ") + label,
                style = MaterialTheme.typography.labelSmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            if (expanded) {
                if (summary.files.isNotEmpty()) {
                    Spacer(modifier = Modifier.height(4.dp))
                    for (path in summary.files) {
                        Text(
                            text = path,
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }
                summary.commit?.let {
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "commit $it",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
        }
    }
}

/** Any other system row (a failure marker): a slim machine line, not a
 *  fake agent bubble. */
@Composable
private fun MachineLine(content: String) {
    Text(
        text = content,
        style = MaterialTheme.typography.labelSmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 12.dp, vertical = 4.dp)
    )
}

/** A tool-result message: a compact labeled row with a collapsed preview that
 * expands to the full result on tap, instead of dumping the raw payload. */
@Composable
private fun ToolResultRow(content: String) {
    var expanded by remember { mutableStateOf(false) }
    val toolName = remember(content) {
        val raw = content.trim()
        val first = raw.takeWhile { it.isLetterOrDigit() || it == '_' || it == ':' || it == '.' || it == '-' }
        if (first.startsWith("{") || first.startsWith("[")) "tool result" else first.take(24)
    }
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 8.dp, vertical = 2.dp)
            .clickable { expanded = !expanded },
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.4f))
    ) {
        Column(modifier = Modifier.padding(10.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    text = if (expanded) "▾ $toolName" else "▸ $toolName",
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Spacer(modifier = Modifier.width(8.dp))
                Text(
                    text = if (content.length <= 60) content.trim() else content.trim().take(60) + "…",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    maxLines = if (expanded) Int.MAX_VALUE else 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
        }
    }
}

@Composable
private fun ContentBubble(content: String, bg: androidx.compose.ui.graphics.Color, text: androidx.compose.ui.graphics.Color, isUser: Boolean) {
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = if (isUser) 48.dp else 8.dp, vertical = 2.dp),
        colors = CardDefaults.cardColors(containerColor = bg)
    ) {
        Column(modifier = Modifier.padding(12.dp)) {
            if (!isUser) {
                Text(
                    "Agent",
                    style = MaterialTheme.typography.labelSmall,
                    color = text.copy(alpha = 0.7f)
                )
                Spacer(modifier = Modifier.height(4.dp))
            }
            Text(
                text = content,
                style = MaterialTheme.typography.bodyMedium,
                color = text
            )
        }
    }
}
