package com.yaah.client.ui.screens

import android.content.Context
import android.net.Uri
import androidx.compose.foundation.layout.*
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import com.yaah.client.api.YaahClient
import com.yaah.client.model.ConversationItem
import com.yaah.client.model.HostInfo
import com.yaah.client.util.Store
import com.yaah.client.ui.YAAHTheme
import kotlinx.coroutines.*
import retrofit2.Response

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MainScreen() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var showHostPicker by remember { mutableStateOf(true) }
    var selectedHost by remember { mutableStateOf<HostEntry?>(null) }
    var selectedConversation by remember { mutableStateOf<ConversationItem?>(null) }
    // The host a pending conversation was created under. A created chat must
    // open only against that host, so a create that finishes after the user
    // switched hosts does not open that chat on the wrong desktop.
    var selectedConversationHost by remember { mutableStateOf<HostEntry?>(null) }
    // Auto-connect with the saved host ONLY on the first screen of the app.
    // Without this flag the picker's auto-connect fired again each time the
    // user opened it with the back arrow, and it jumped straight back to the
    // list, so the host and passphrase could never be changed.
    var autoConnected by remember { mutableStateOf(false) }

    if (showHostPicker) {
        HostPickerScreen(
            context,
            scope = scope,
            autoConnect = !autoConnected,
            onHostSelected = { host ->
                selectedHost = host
                autoConnected = true
                showHostPicker = false
                // A new host was chosen: drop any pending creation bound to the
                // old host so it cannot open that chat on the wrong desktop.
                selectedConversation = null
                selectedConversationHost = null
            }
        )
    } else {
        ConversationListScreen(
            scope = scope,
            host = selectedHost!!,
            onBack = { showHostPicker = true },
            onConversationSelected = { conv, host ->
                // The list passes its own host so a created chat opens only
                // against the desktop that created it. Storing the passed
                // host (not selectedHost) keeps the binding if the user
                // switches hosts while the create request is in flight.
                // HostEntry is a data class, so equality is the connection
                // (name, baseUrl, passphrase). A create that finishes after
                // the user moved to another host must not replace the chat
                // they opened there: write the selection only when the host
                // that made the create is still the active one.
                if (host == selectedHost) {
                    selectedConversation = conv
                    selectedConversationHost = host
                }
            }
        )
    }

    val creatingForCurrentHost =
        selectedConversation != null && selectedConversationHost == selectedHost
    if (creatingForCurrentHost) {
        val conv = selectedConversation!!
        // key(conv.id): each conversation gets its OWN state (transcript,
        // chosen model, scroll position, live rows). Without it, opening a
        // second chat reused the first chat's state, and a model picked in
        // chat A was sent from chat B.
        key(conv.id) {
            ConversationDetailScreen(
                scope = scope,
                convId = conv.id.toString(),
                // The chat's workspace, straight from the list row. The detail
                // screen also reads it from the snapshot.
                workspaceId = conv.workspace ?: "",
                host = selectedHost!!,
                onBack = { selectedConversation = null; selectedConversationHost = null }
            )
        }
    }
}

data class HostEntry(
    val name: String,
    val baseUrl: String,
    val passphrase: String?
)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun HostPickerScreen(
    context: android.content.Context,
    scope: CoroutineScope,
    autoConnect: Boolean,
    onHostSelected: (HostEntry) -> Unit
) {
    val manualHostState = remember { mutableStateOf("") }
    val manualPassphraseState = remember { mutableStateOf("") }
    val connectingState = remember { mutableStateOf(false) }
    val errorState = remember { mutableStateOf<String?>(null) }

    // Restore saved connection settings so they survive app restarts. On the
    // first screen of the app (autoConnect) also connect at once; when the
    // user opened this screen to CHANGE host, only fill the fields and wait.
    LaunchedEffect(Unit) {
        val (savedHost, savedPass) = Store.load(context)
        if (savedHost.isNotBlank()) {
            manualHostState.value = savedHost
            manualPassphraseState.value = savedPass
            if (autoConnect) {
                connect(context, scope, savedHost, savedPass, connectingState, errorState, onHostSelected)
            }
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(16.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.Center
    ) {
        Text("YAAH Thin Client", style = MaterialTheme.typography.headlineLarge)
        Spacer(modifier = Modifier.height(32.dp))

        Text(
            "Connect to a YAAH desktop on your network",
            style = MaterialTheme.typography.bodyLarge
        )
        Spacer(modifier = Modifier.height(16.dp))

        OutlinedTextField(
            value = manualHostState.value,
            onValueChange = { manualHostState.value = it },
            placeholder = { Text("e.g., 192.168.1.100:8765") },
            modifier = Modifier.fillMaxWidth()
        )
        Spacer(modifier = Modifier.height(8.dp))

        // The passphrase is a secret: mask it by default, with a toggle to
        // show it while typing. It was shown in clear text before, readable
        // from a distance on the connection screen.
        var showPassphrase by remember { mutableStateOf(false) }
        OutlinedTextField(
            value = manualPassphraseState.value,
            onValueChange = { manualPassphraseState.value = it },
            placeholder = { Text("Passphrase (if required)") },
            singleLine = true,
            visualTransformation = if (showPassphrase) {
                androidx.compose.ui.text.input.VisualTransformation.None
            } else {
                androidx.compose.ui.text.input.PasswordVisualTransformation()
            },
            trailingIcon = {
                // A text toggle, not an icon: the eye icons live in the
                // material-icons-extended library, which this app does not
                // ship (several MB for two glyphs).
                TextButton(onClick = { showPassphrase = !showPassphrase }) {
                    Text(if (showPassphrase) "Hide" else "Show")
                }
            },
            keyboardOptions = androidx.compose.foundation.text.KeyboardOptions(
                keyboardType = androidx.compose.ui.text.input.KeyboardType.Password
            ),
            modifier = Modifier.fillMaxWidth()
        )

        if (errorState.value != null) {
            Spacer(modifier = Modifier.height(8.dp))
            Text(errorState.value!!, color = MaterialTheme.colorScheme.error)
        }

        Spacer(modifier = Modifier.height(16.dp))

        Button(
            onClick = {
                val hostInput = manualHostState.value
                if (hostInput.isBlank()) return@Button
                connect(context, scope, hostInput, manualPassphraseState.value, connectingState, errorState, onHostSelected)
            },
            enabled = !connectingState.value
        ) {
            if (connectingState.value) {
                CircularProgressIndicator(modifier = Modifier.size(20.dp))
            } else {
                Text("Connect")
            }
        }

        // Build stamp: lets the user confirm which build is on the phone.
        Spacer(modifier = Modifier.height(24.dp))
        Text(
            text = "YAAH thin client ${com.yaah.client.BuildConfig.VERSION_NAME} — built ${com.yaah.client.BuildConfig.BUILD_TIME}",
            style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
    }
}

/**
 * Validate a host/passphrase over the network and persist them on success.
 * Persists before switching screens so a restart reuses the same connection.
 */
private fun connect(
    context: Context,
    scope: CoroutineScope,
    host: String,
    passphrase: String,
    connecting: androidx.compose.runtime.MutableState<Boolean>,
    error: androidx.compose.runtime.MutableState<String?>,
    onHostSelected: (HostEntry) -> Unit
) {
    connecting.value = true
    // Default to the YAAH remote port when the host has none.
    val hostWithPort = if (host.contains(":")) host else "$host:8765"
    scope.launch(Dispatchers.IO) {
        // Retry transient failures (unstable WiFi, slow handshakes) a few
        // times before giving up and showing the error state.
        val response = retryConnect(hostWithPort, passphrase.ifBlank { null })
        if (response != null) {
            Store.save(context, host, passphrase)
            withContext(Dispatchers.Main) {
                onHostSelected(HostEntry(host, "http://$hostWithPort/", passphrase.ifBlank { null }))
            }
        } else {
            withContext(Dispatchers.Main) {
                error.value = "Connection failed: can't reach $hostWithPort"
                connecting.value = false
            }
        }
    }
}

/**
 * Validate the connection by calling getHostInfo, retrying transient failures
 * (unstable USB/WiFi link, slow handshakes) a few times with backoff before
 * returning null so the caller can show the error state.
 */
private suspend fun retryConnect(
    hostWithPort: String,
    passphrase: String?
): Response<HostInfo>? {
    val client = YaahClient("http://$hostWithPort/", passphrase)
    val service = client.getService()
    repeat(4) { attempt ->
        try {
            val response = service.getHostInfo()
            if (response.isSuccessful) return response
        } catch (e: Exception) {
            // transient failure; retry below with backoff
        }
        if (attempt < 3) delay(1500L * (attempt + 1))
    }
    return null
}