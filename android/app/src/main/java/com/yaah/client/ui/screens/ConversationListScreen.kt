package com.yaah.client.ui.screens

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.KeyboardArrowDown
import androidx.compose.material.icons.filled.KeyboardArrowRight
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.yaah.client.api.YaahClient
import com.yaah.client.model.ConversationItem
import com.yaah.client.model.NewConversationRequest
import kotlinx.coroutines.*

/** Sentinel key for the "Default" (no workspace) group. */
private const val DEFAULT_KEY = "\u0000"

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConversationListScreen(
    scope: CoroutineScope,
    host: HostEntry,
    onBack: () -> Unit,
    onConversationSelected: (ConversationItem, HostEntry) -> Unit
) {
    var conversations by remember { mutableStateOf<List<ConversationItem>>(emptyList()) }
    var loading by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf<String?>(null) }
    // Collapsed workspace groups, keyed by workspace path (DEFAULT_KEY for the
    // Default group). Survives recomposition; resets if the host changes.
    var collapsed by remember(host) { mutableStateOf<Set<String>>(emptySet()) }
    // New-chat flow (#842): the group a "new chat" was requested for, the
    // error from a refused create, and whether a create is in flight.
    var creatingIn by remember { mutableStateOf<String?>(null) }
    var createError by remember { mutableStateOf<String?>(null) }
    // The desktop's workspace registry. The conversation list alone shows only
    // the workspaces that already have chats; the registry adds the empty
    // ones, so a chat can be started in any desktop workspace (sidebar parity).
    var workspacePaths by remember(host) { mutableStateOf<List<String>>(emptyList()) }

    // Load the workspace registry once per host. A failure here only means
    // the empty workspaces are not listed: groups then come from chats alone.
    LaunchedEffect(host) {
        try {
            val resp = withContext(Dispatchers.IO) {
                YaahClient(host.baseUrl, host.passphrase).getService().listLocalWorkspaces()
            }
            workspacePaths = resp.body()
                ?.mapNotNull { it.path?.takeIf(String::isNotBlank) }
                ?: emptyList()
        } catch (e: Exception) {
            workspacePaths = emptyList()
        }
    }

    // Auto-refresh the list so new conversations appear without a manual pull.
    // Runs while this screen is in the composition; stops on error for Retry.
    LaunchedEffect(host) {
        error = null
        while (true) {
            val convs = fetchConversations(host)
            if (convs == null) {
                error = "Failed to load conversations"
                break
            }
            conversations = convs
            loading = false
            error = null
            delay(15_000)
        }
    }

    val groups = remember(conversations, workspacePaths) {
        buildGroups(conversations, workspacePaths)
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(host.name) },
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
                contentAlignment = androidx.compose.ui.Alignment.Center
            ) {
                CircularProgressIndicator()
            }
        } else if (error != null) {
            Column(
                modifier = Modifier.fillMaxSize().padding(padding).padding(16.dp),
                horizontalAlignment = androidx.compose.ui.Alignment.CenterHorizontally
            ) {
                Text("Error: $error")
                Spacer(modifier = Modifier.height(16.dp))
                Button(onClick = {
                    scope.launch {
                        val convs = fetchConversations(host)
                        if (convs != null) {
                            conversations = convs
                            loading = false
                            error = null
                        }
                    }
                }) {
                    Text("Retry")
                }
            }
        } else {
            // Grouped by workspace: a collapsible header per group, then its rows.
            // Flattened into one entry list so LazyColumn can key every item
            // (header vs row) without the nested-"items" receiver problem.
            val entries = remember(groups, collapsed) {
                val list = mutableListOf<ListEntry>()
                for (group in groups) {
                    val expanded = !collapsed.contains(group.key)
                    list.add(ListEntry.Header(group.key, group.label, group.items.size, expanded))
                    if (expanded) {
                        list.addAll(group.items.map { ListEntry.Row(it) })
                    }
                }
                list
            }
            Column(modifier = Modifier.fillMaxSize().padding(padding)) {
                // A refused "new chat" is shown, never silent.
                if (createError != null) {
                    Text(
                        text = createError!!,
                        color = MaterialTheme.colorScheme.error,
                        style = MaterialTheme.typography.bodySmall,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 12.dp, vertical = 6.dp)
                    )
                }
                LazyColumn(modifier = Modifier.fillMaxSize()) {
                    // Empty desktop: say so, and keep the Default header (with
                    // its "+" button) above so the first chat is one tap away.
                    if (groups.all { it.items.isEmpty() }) {
                        item(key = "empty_state") {
                            Text(
                                text = "This desktop has no chats yet. Tap + to start one.",
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .padding(horizontal = 16.dp, vertical = 12.dp)
                            )
                        }
                    }
                    items(entries, key = { it.key() }, contentType = { it }) { entry ->
                        when (entry) {
                            is ListEntry.Header -> {
                                WorkspaceGroupHeader(
                                    key = entry.key,
                                    label = entry.label,
                                    count = entry.count,
                                    expanded = entry.expanded,
                                    // While this group's create is in flight the
                                    // button shows progress, not a second tap.
                                    busy = creatingIn == entry.key,
                                    onNewChat = { key ->
                                        if (creatingIn != null) return@WorkspaceGroupHeader
                                        creatingIn = key
                                        createError = null
                                        scope.launch {
                                            try {
                                                val conv = createConversationIn(host, groups, key)
                                                // Open the new chat right away, the
                                                // same way a tap on a row does.
                                                onConversationSelected(conv, host)
                                            } catch (e: Exception) {
                                                createError = e.message ?: "Could not create the chat."
                                            } finally {
                                                creatingIn = null
                                            }
                                        }
                                    },
                                    onClick = {
                                        collapsed = if (entry.expanded) {
                                            collapsed + entry.key
                                        } else {
                                            collapsed - entry.key
                                        }
                                    }
                                )
                            }
                            is ListEntry.Row ->
                                ConversationRow(entry.conv, onClick = { onConversationSelected(entry.conv, host) })
                        }
                    }
                }
            }
        }
    }
}

/**
 * Create a conversation on the desktop in the workspace of group [key], and
 * return the new row. [key] is the group key: a raw workspace path, or
 * DEFAULT_KEY for the Default (no folder) group.
 */
private suspend fun createConversationIn(
    host: HostEntry,
    groups: List<WsGroup>,
    key: String
): ConversationItem {
    val group = groups.firstOrNull { it.key == key }
        ?: throw IllegalStateException("That workspace is no longer in the list.")
    val body = NewConversationRequest(
        title = "New chat",
        // null = the desktop's Default pseudo-workspace. The path travels raw:
        // it came from this desktop's own conversation list.
        workspace = if (group.isDefault) null else group.key
    )
    val response = withContext(Dispatchers.IO) {
        YaahClient(host.baseUrl, host.passphrase).getService().createConversation(body)
    }
    if (!response.isSuccessful) {
        throw java.io.IOException("The desktop refused the new chat (HTTP ${response.code()}).")
    }
    val id = response.body()?.id ?: throw java.io.IOException("The desktop sent no chat id.")
    // Build the row from what we asked for. The list refreshes on its own
    // poll and replaces this with the desktop's real row.
    return ConversationItem(
        id = id,
        title = body.title,
        workspace = body.workspace,
        created_at = null,
        updated_at = null,
        chat_type = null,
        model = null,
        effort = null,
        revision = null
    )
}

/** Fetch the conversation list, or null if the request failed. */
suspend fun fetchConversations(host: HostEntry): List<ConversationItem>? {
    try {
        val client = YaahClient(host.baseUrl, host.passphrase)
        val response = withContext(Dispatchers.IO) {
            client.getService().listConversations()
        }
        return if (response.isSuccessful && response.body() != null) response.body() else null
    } catch (e: Exception) {
        return null
    }
}

/** A workspace group: its display label plus the conversations filed under it. */
private data class WsGroup(
    val key: String,
    val label: String,
    val isDefault: Boolean,
    val items: List<ConversationItem>
)

/** One row of the grouped list — either a workspace header or a conversation.
 *  Kept flat so LazyColumn can key each item independently. */
private sealed class ListEntry {
    abstract fun key(): String

    data class Header(
        val key: String,
        val label: String,
        val count: Int,
        val expanded: Boolean
    ) : ListEntry() {
        override fun key(): String = "h_$key"
    }

    data class Row(val conv: ConversationItem) : ListEntry() {
        override fun key(): String = "r_${conv.id}"
    }
}

/** Group conversations by workspace. Default (null/blank path) first, then the
 *  rest ordered by most-recent activity. Conversation timestamps move on every
 *  streamed message, so updated_at is the right recency signal here. */
private fun buildGroups(
    convs: List<ConversationItem>,
    workspacePaths: List<String> = emptyList()
): List<WsGroup> {
    val byKey = LinkedHashMap<String, MutableList<ConversationItem>>()
    for (c in convs) {
        val key = if (c.workspace.isNullOrBlank()) DEFAULT_KEY else c.workspace
        byKey.getOrPut(key) { mutableListOf() }.add(c)
    }
    // Registered workspaces with no chats yet still get a group, so a chat
    // can be started in them. The Default pseudo-workspace is always offered.
    for (path in workspacePaths) {
        byKey.getOrPut(path) { mutableListOf() }
    }
    byKey.getOrPut(DEFAULT_KEY) { mutableListOf() }
    return byKey.entries.map { (key, items) ->
        val isDefault = key == DEFAULT_KEY
        WsGroup(
            key = key,
            label = if (isDefault) "Default" else basename(key),
            isDefault = isDefault,
            items = items
        )
    }.sortedWith(
        compareBy<WsGroup>({ if (it.isDefault) 0 else 1 })
            .thenByDescending { newestUpdated(it.items) }
    )
}

private fun newestUpdated(items: List<ConversationItem>): String =
    items.maxOfOrNull { it.updated_at ?: "" } ?: ""

/** Last path segment, for both POSIX and Windows paths. */
private fun basename(path: String): String {
    val idx = path.lastIndexOf('/') coalesceLast path.lastIndexOf('\\')
    return if (idx >= 0 && idx < path.length - 1) path.substring(idx + 1) else path
}

private infix fun Int.coalesceLast(other: Int): Int = if (this >= 0) this else other

@Composable
private fun WorkspaceGroupHeader(
    key: String,
    label: String,
    count: Int,
    expanded: Boolean,
    busy: Boolean,
    onNewChat: (String) -> Unit,
    onClick: () -> Unit
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick)
            .padding(start = 12.dp, end = 4.dp, top = 8.dp, bottom = 8.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Icon(
            imageVector = if (expanded) Icons.Default.KeyboardArrowDown else Icons.Default.KeyboardArrowRight,
            contentDescription = if (expanded) "Collapse group" else "Expand group"
        )
        Spacer(modifier = Modifier.width(8.dp))
        Text(
            text = label,
            style = MaterialTheme.typography.titleSmall,
            modifier = Modifier.weight(1f)
        )
        Text(
            text = "$count",
            style = MaterialTheme.typography.labelMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        // New chat in this workspace (#842). A separate touch target: tapping
        // it must not also collapse the group. It hands back the group KEY
        // (the raw workspace path), not the label: two folders can share a
        // basename, and the label is only for display.
        IconButton(
            onClick = { onNewChat(key) },
            enabled = !busy
        ) {
            if (busy) {
                CircularProgressIndicator(modifier = Modifier.size(18.dp), strokeWidth = 2.dp)
            } else {
                Icon(
                    imageVector = Icons.Default.Add,
                    contentDescription = "New chat in $label"
                )
            }
        }
    }
}
