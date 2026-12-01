package com.yaah.client.api

import com.yaah.client.model.HostTurnRequest
import com.yaah.client.model.TurnEvent
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import retrofit2.Response

/** The result of one turn sent to the desktop. */
sealed class TurnOutcome {
    /** The desktop accepted the turn and the stream ended. [errors] holds any
     *  error events the desktop reported during the run. */
    data class Completed(val errors: List<String>) : TurnOutcome()

    /** The desktop refused the turn before it started (409 busy, 404, 401...). */
    data class Refused(val status: Int, val detail: String) : TurnOutcome()
}

/**
 * Send one message and read the desktop's event stream until it ends.
 *
 * The turn runs ON THE DESKTOP. This phone does no model work: it reads the
 * same NDJSON events the desktop window reads. [onEvent] fires for each event
 * AS IT ARRIVES, so the screen can show live text and tool activity while the
 * run is live.
 *
 * A failure is never silent: an `error` event is returned in
 * [TurnOutcome.Completed.errors], and a refused request (non-2xx status) is
 * returned as [TurnOutcome.Refused] with the server's reason.
 */
suspend fun streamTurn(
    service: YaahApiService,
    conversationId: Int,
    message: String,
    modelOverride: String?,
    onEvent: (TurnEvent) -> Unit
): TurnOutcome = withContext(Dispatchers.IO) {
    val response: Response<okhttp3.ResponseBody> = try {
        service.startHostTurn(
            conversationId,
            HostTurnRequest(message = message, model_override = modelOverride ?: "")
        )
    } catch (e: Exception) {
        // A transport failure (desktop went away mid-send). Report it as a
        // refusal with the cause, so the user sees why nothing ran.
        return@withContext TurnOutcome.Refused(0, e.message ?: "connection failed")
    }
    val body = response.body()
    if (body != null) {
        try {
            val errors = mutableListOf<String>()
            val source = body.source()
            // readUtf8Line() blocks until one full line has arrived, then
            // returns it. So each event reaches the screen the moment the
            // desktop writes it, and the loop ends when the stream ends.
            while (true) {
                val line = try {
                    source.readUtf8Line()
                } catch (e: Exception) {
                    // The connection dropped mid-run. What arrived so far
                    // stands; the desktop keeps running its own turn.
                    errors += "Connection lost: ${e.message ?: "stream ended"}"
                    break
                } ?: break
                if (line.isBlank()) continue
                val event = parseTurnEvent(line) ?: continue
                event.errorText?.let { errors += it }
                onEvent(event)
            }
            return@withContext TurnOutcome.Completed(errors)
        } finally {
            body.close()
        }
    }
    val detail = try {
        val raw = response.errorBody()?.string()
        if (raw.isNullOrBlank()) null
        else JSONObject(raw).optString("detail", "").ifBlank { null }
    } catch (e: Exception) {
        null
    } ?: response.message().ifBlank { "HTTP ${response.code()}" }
    TurnOutcome.Refused(response.code(), detail)
}

/** Parse one NDJSON line. Returns null for a line that is not a JSON object
 *  with a type. Exposed for tests. */
internal fun parseTurnEvent(line: String): TurnEvent? = try {
    val obj = JSONObject(line)
    val type = obj.optString("type", "")
    if (type.isBlank()) null
    else TurnEvent(
        type = type,
        text = obj.optString("text", "").ifBlank { null },
        message = obj.optString("message", "").ifBlank { null },
        kind = obj.optString("kind", "").ifBlank { null }
    )
} catch (e: Exception) {
    null
}
