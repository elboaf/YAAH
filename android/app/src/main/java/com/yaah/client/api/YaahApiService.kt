package com.yaah.client.api

import com.yaah.client.model.*
import retrofit2.http.*
import retrofit2.http.Streaming
import retrofit2.Response
import retrofit2.http.Body

/**
 * The thin client's view of a YAAH desktop's API.
 *
 * A thin client has no agent, no model, and no tools. It is a screen and a
 * keyboard for the desktop. So it does two kinds of call:
 *
 * 1. READ what the desktop owns (handshake, conversation list, transcript
 *    snapshot, model list, workspace registry).
 * 2. ASK the desktop to act (create a conversation, run a turn, stop a run)
 *    through the thin-client host surface under `api/remote/host/...`.
 *
 * It never uses the paired-desktop routes (`api/remote/devices/...`) or the
 * lease/commit protocol: those are for a desktop that drives ANOTHER desktop,
 * where the caller runs the model and the owner only stores the transcript.
 */
interface YaahApiService {
    @GET("api/remote/info")
    suspend fun getHostInfo(): Response<HostInfo>

    @GET("api/remote/conversations")
    suspend fun listConversations(): Response<List<ConversationItem>>

    @GET("api/remote/conversations/{conversationId}/snapshot")
    suspend fun getConversationSnapshot(
        @Path("conversationId") conversationId: String
    ): Response<RemoteSnapshot>

    @GET("api/models/available")
    suspend fun getAvailableModels(): Response<AvailableModels>

    /** This desktop's own workspace registry (the sidebar's workspace list). */
    @GET("api/workspaces/local")
    suspend fun listLocalWorkspaces(): Response<List<WorkspaceRow>>

    // ---- Thin-client host surface (#842) -----------------------------------
    // A turn sent here runs ON THE DESKTOP through the desktop's own agent
    // loop: same model, tools, skills and transcript as a message typed in
    // the desktop window.

    /** Create a conversation on the desktop, in one of its workspaces. */
    @POST("api/remote/host/conversations")
    suspend fun createConversation(
        @Body body: NewConversationRequest
    ): Response<CreatedConversation>

    /** Local conversations with a turn in flight on the desktop. */
    @GET("api/remote/host/running")
    suspend fun hostRunning(): Response<HostRunning>

    /** Run one turn on the desktop. Streams NDJSON; read with [streamTurn].
     *  @Streaming is load-bearing: without it Retrofit buffers the whole
     *  response before returning, so the read loop in [streamTurn] would
     *  never see events until the desktop run ends. */
    @Streaming
    @POST("api/remote/host/conversations/{conversationId}/turns")
    suspend fun startHostTurn(
        @Path("conversationId") conversationId: Int,
        @Body body: HostTurnRequest
    ): Response<okhttp3.ResponseBody>

    /** Ask a turn that runs on the desktop to stop after its current step. */
    @POST("api/remote/host/conversations/{conversationId}/cancel")
    suspend fun cancelHostTurn(
        @Path("conversationId") conversationId: Int
    ): Response<okhttp3.ResponseBody>
}
