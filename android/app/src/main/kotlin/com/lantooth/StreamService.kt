package com.lantooth

import android.annotation.SuppressLint
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.media.AudioDeviceInfo
import android.net.wifi.WifiManager
import android.os.Binder
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.Process
import android.os.SystemClock
import android.util.Log
import androidx.core.app.NotificationCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineExceptionHandler
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.net.BindException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.security.SecureRandom
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.roundToInt

private const val TAG = "LANTooth/Stream"
private const val NOTIF_ID = 1
private const val CHANNEL_ID = "lantooth_stream"
private const val CONNECT_CHANNEL_ID = "lantooth_connect_request"

private const val ACTION_CONNECT_REJECT = "com.lantooth.CONNECT_REJECT"
private const val EXTRA_ID_HEX = "id_hex"

private const val PREFS_SETTINGS = "lantooth_settings"
private const val PREF_MODE = "mode"
private const val PREF_MIC = "mic_device"         // SavedDevice.encode()
private const val PREF_OUTPUT = "output_device"

// Neither audio direction is guaranteed continuous (mic can be muted/PTT-idle), so
// liveness is tracked via a dedicated keepalive control packet sent independently
// of audio content — losing that for LIVENESS_TIMEOUT_MS means the PC is gone.
private const val KEEPALIVE_INTERVAL_MS = 1000L
private const val LIVENESS_TIMEOUT_MS = 6000L

// How long a locked mic stays entitled to come back on after the link was lost.
private const val MIC_RESUME_MS = 30_000L

// Pause before listening again after an error.
private const val RETRY_DELAY_MS = 2_000L

// A gap this long between captured frames means capture stopped delivering (mic
// reopening after a route change): advance the audio seq by the time that passed,
// so the PC sees a pause instead of a burst of network delay. Shorter gaps are
// ordinary read jitter; the capture queue holds at most 80ms.
private const val SEQ_GAP_MS = 100L

enum class StreamMode { HEADSET, MIC_ONLY }

data class PendingConnectRequest(val name: String, val ip: String, val idHex: String, val code: String)

/**
 * Persistent foreground service. Android is the server: binds UDP port 7890,
 * runs a connect-request loop, then streams audio once a PC connects.
 *
 * Lifecycle:
 *   1. MainActivity starts + binds this service.
 *   2. Service immediately binds port 7890 and waits for a PC to connect by IP.
 *   3. PC sends CONNECT_REQ -> Accept/Reject (skipped if already trusted) -> session -> streaming.
 *   4. On disconnect (BYE, liveness timeout, or [disconnectSession]): loops back and waits again.
 */
class StreamService : Service() {

    /** Callbacks may come from any thread. */
    interface Listener {
        fun onConnectionChanged(connected: Boolean, pcIp: String) {}
        /** The session was ended on purpose, by the PC or here (a lost link may come back by itself). */
        fun onHungUp() {}
        fun onPendingRequestChanged(request: PendingConnectRequest?) {}
        fun onMicChanged() {}
    }

    private val listeners = CopyOnWriteArraySet<Listener>()
    fun addListener(l: Listener) { listeners.add(l) }
    fun removeListener(l: Listener) { listeners.remove(l) }

    inner class LocalBinder : Binder() {
        fun getService() = this@StreamService
    }

    private val binder = LocalBinder()
    private val exceptionHandler = CoroutineExceptionHandler { _, e ->
        Log.e(TAG, "Unhandled coroutine error: ${e.message}", e)
    }
    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob() + exceptionHandler)

    // The session loops decode, encode and send in real time: own threads at audio
    // priority, so other work on a slow phone can't hold them up.
    private val sendThread = audioDispatcher("lantooth-send")
    private val recvThread = audioDispatcher("lantooth-recv")

    private fun audioDispatcher(name: String) = Executors.newSingleThreadExecutor { work ->
        Thread({
            runCatching { Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO) }
            work.run()
        }, name)
    }.asCoroutineDispatcher()

    private lateinit var pairingManager: PairingManager
    private lateinit var audio: AudioEngine
    private lateinit var mediaCtrl: MediaControlManager

    private val settingsPrefs by lazy { getSharedPreferences(PREFS_SETTINGS, MODE_PRIVATE) }

    // Phone Wi-Fi power save batches incoming packets at beacon intervals
    // (100-300ms) whenever the radio thinks it is idle — the dominant source of
    // jitter/concealment on this link. Held for the duration of a session only.
    // LOW_LATENCY (API 29+) only takes effect while the screen is on and the app
    // is foreground, HIGH_PERF covers the rest on the Android versions that still
    // honour it; holding both is allowed.
    private val wifiLocks by lazy {
        val wm = applicationContext.getSystemService(WIFI_SERVICE) as WifiManager
        buildList {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                add(wm.createWifiLock(WifiManager.WIFI_MODE_FULL_LOW_LATENCY, "LANTooth:lowlatency"))
            }
            @Suppress("DEPRECATION")
            add(wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "LANTooth:highperf"))
        }.onEach { it.setReferenceCounted(false) }
    }
    private val wakeLock by lazy {
        (getSystemService(POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "LANTooth:stream")
            .apply { setReferenceCounted(false) }
    }

    // Server sockets
    @Volatile private var pairingSocket: DatagramSocket? = null
    // Audio is sent and received on the same socket/port (audioSocket, port
    // advertised to the PC as android_audio_port) — a separate ephemeral socket
    // for sending would use a different local port, and Windows Firewall's
    // stateful inbound filtering only allows return traffic on the exact
    // (remote IP, remote port) the PC already sent to, silently dropping mic
    // audio arriving from any other port.
    @Volatile private var audioSocket: DatagramSocket? = null

    // Streaming session state
    // sendCipher is the phone -> PC key (null = no session); recvCipher the PC -> phone key.
    @Volatile private var sendCipher: CryptoEngine.PacketCipher? = null
    @Volatile private var recvCipher: CryptoEngine.PacketCipher? = null
    @Volatile private var pcAddr: InetAddress? = null
    @Volatile private var pcAudioPort: Int = 0
    @Volatile private var ourStreamId: Int = 0
    @Volatile private var theirStreamId: Int = 0
    @Volatile private var jitterBuffer: JitterBuffer? = null
    // A fresh window per session: the PC's send counter restarts at 0 every session,
    // so a window carried over from the previous one would reject all of it.
    @Volatile private var replayWindow = CryptoEngine.AntiReplayWindow()
    @Volatile private var linkMeter = LinkMeter()   // loss of the PC -> phone stream, for our reports
    // The PC's reports on our mic stream; applied by the send loop, which owns the encoder.
    private val pcReports = ConcurrentLinkedQueue<Protocol.LinkReport>()

    @Volatile private var mode: StreamMode = StreamMode.HEADSET
    // The mic starts muted; it is active while Talk is held or while locked on.
    @Volatile private var micActive = false
    @Volatile var isMicLocked = false
        private set
    @Volatile private var micResumePc: String? = null     // PC whose lost link may bring the locked mic back...
    @Volatile private var micResumeUntilMs = 0L           // ...until then
    @Volatile private var endedByHangUp = false           // either side disconnected on purpose
    @Volatile private var statusText = "Starting…"
    val isMicActive: Boolean get() = micActive
    private val sendCounter = AtomicLong(0)

    // State exposed to MainActivity / ControlActivity
    @Volatile var isConnected: Boolean = false
        private set
    @Volatile var currentPcIp: String = ""
        private set
    @Volatile var pendingRequest: PendingConnectRequest? = null
        private set

    // ---------------------------------------------------------------------------
    // Lifecycle
    // ---------------------------------------------------------------------------

    override fun onCreate() {
        super.onCreate()
        pairingManager = PairingManager(this, scope)
        audio = AudioEngine(this)
        mediaCtrl = MediaControlManager(this) { cmd, value -> sendControlCommand(cmd, value) }
        createNotificationChannel()
        createConnectRequestChannel()

        mode = runCatching {
            StreamMode.valueOf(settingsPrefs.getString(PREF_MODE, StreamMode.HEADSET.name)!!)
        }.getOrDefault(StreamMode.HEADSET)
        applySavedDevices()
        mediaCtrl.setMicActive(false)

        // Start foreground immediately (Android 14+ requirement)
        startForeground(NOTIF_ID, mediaCtrl.buildNotification(
            CHANNEL_ID, "LANTooth", statusText
        ).build())

        // No network discovery: the PC connects to this phone's IP (typed in
        // once on the PC, which remembers it; shown on MainActivity).
        Log.d(TAG, "Codec: ${Codec.libraryVersion}")

        scope.launch { serverLoop() }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            MediaControlManager.ACTION_PLAY_PAUSE -> sendControlCommand(Protocol.CMD_PLAY_PAUSE, 0)
            MediaControlManager.ACTION_NEXT       -> sendControlCommand(Protocol.CMD_NEXT_TRACK, 0)
            MediaControlManager.ACTION_PREV       -> sendControlCommand(Protocol.CMD_PREV_TRACK, 0)
            MediaControlManager.ACTION_MIC_ON     -> setMicLocked(true)
            MediaControlManager.ACTION_MIC_OFF    -> setMicLocked(false)
            ACTION_CONNECT_REJECT -> intent.getStringExtra(EXTRA_ID_HEX)?.let {
                pairingManager.resolvePending(it, false)
                clearPendingRequest(it)
            }
        }
        // Not sticky: Android 14+ forbids a microphone-type foreground service from
        // being (re)started from the background, so a system restart would just
        // crash. The user reopens the app instead.
        return START_NOT_STICKY
    }

    override fun onBind(intent: Intent): IBinder = binder

    override fun onDestroy() {
        if (sendCipher != null) sendBye()
        sendCipher = null
        // Cancel the send/recv loop coroutines FIRST — closing sockets and releasing
        // audio while they're still running races them against this cleanup (they'll
        // hit a closed socket or an already-stopped AudioRecord and throw).
        scope.coroutineContext[Job]?.cancel()
        pendingRequest?.let { clearPendingRequest(it.idHex) }   // nobody is left to answer its notification
        pairingSocket?.close()
        audioSocket?.close()
        sendThread.close()
        recvThread.close()
        audio.release()
        mediaCtrl.release()
        releaseLocks()
        super.onDestroy()
    }

    // ---------------------------------------------------------------------------
    // Server loop — runs for the lifetime of the service
    // ---------------------------------------------------------------------------

    private suspend fun serverLoop() {
        while (scope.isActive) {
            try {
                serveOnce(pairingSocket())
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (!scope.isActive) return   // service stopped, which closes the socket
                // Whatever went wrong (Wi-Fi gone, port in use, no codec), this loop is the
                // only thing that answers PCs: never let it end while the service runs.
                Log.w(TAG, "Server loop error: ${e.message}", e)
                setStatus(if (e is BindException) "Port ${Protocol.PAIRING_PORT} is in use — retrying" else "Network problem — retrying")
                pairingSocket?.close()
                pairingSocket = null
                delay(RETRY_DELAY_MS)
            }
        }
    }

    /** The socket PCs connect to, (re)opened when needed. */
    private fun pairingSocket(): DatagramSocket = pairingSocket ?: DatagramSocket(null).also {
        try {
            it.reuseAddress = true
            it.bind(InetSocketAddress(Protocol.PAIRING_PORT))
        } catch (e: Exception) {
            it.close()
            throw e
        }
        pairingSocket = it
    }

    /** Waits for a PC (up to the listen timeout) and runs one session with it. */
    private suspend fun serveOnce(pSock: DatagramSocket) {
        // Fresh audio socket each cycle so port numbers are unpredictable
        audioSocket?.close()
        val sock = DatagramSocket(0).apply {
            runCatching { trafficClass = Protocol.DEFAULT_DSCP shl 2 }
            receiveBufferSize = 64 * 1024
        }
        audioSocket = sock
        ourStreamId = SecureRandom().nextInt()
        setStatus("Waiting for PC…")
        Log.d(TAG, "Waiting for PC. audio port=${sock.localPort}")

        val session = pairingManager.listenOnSocket(
            sock = pSock,
            ourAudioPort = sock.localPort,
            ourStreamId = ourStreamId,
            timeoutMs = 120_000,
            onConnectRequest = { name, ip, idHex, code -> handleConnectRequest(name, ip, idHex, code) },
            onRequestEnded = { clearPendingRequest(it) },
            onVersionMismatch = { name, _, theirVersion ->
                setStatus("Rejected $name: v$theirVersion ≠ v${Protocol.PROTOCOL_VERSION} — update both apps")
            },
        ) ?: return  // timeout — listen again

        pcAddr = InetAddress.getByName(session.pcIp)
        pcAudioPort = session.pcAudioPort
        theirStreamId = session.pcStreamId
        sendCounter.set(0)
        replayWindow = CryptoEngine.AntiReplayWindow()
        linkMeter = LinkMeter()
        pcReports.clear()
        // DSCP -> WMM: the priority the PC asked for (its access-point mapping is the one tested).
        runCatching { sock.trafficClass = session.dscp shl 2 }
        applySavedDevices()   // ids change when a device is reconnected
        val decoder = Codec.Decoder(session.mediaChannels)
        val jb = JitterBuffer(decoder)
        try {
            jitterBuffer = jb
            endedByHangUp = false
            recvCipher = CryptoEngine.PacketCipher(session.recvKey)
            sendCipher = CryptoEngine.PacketCipher(session.sendKey)
            acquireLocks()
            isConnected = true
            currentPcIp = session.pcIp
            restoreMicAfterLinkLoss(session.pcIdHex)
            mediaCtrl.updatePlayState(true)
            setStatus("Connected: ${session.pcName} (${session.pcIp})")
            listeners.forEach { it.onConnectionChanged(true, session.pcIp) }
            Log.d(TAG, "Session with ${session.pcIp}: ${session.mediaChannels} ch PC->phone")

            // Run audio loops and wait for both to finish
            val sendJob = scope.launch(sendThread) { runSendLoop() }
            val recvJob = scope.launch(recvThread) { runRecvLoop() }
            // Either one ending, however it ended, ends the session for the other too.
            sendJob.invokeOnCompletion { sendCipher = null }
            recvJob.invokeOnCompletion { sendCipher = null }
            sendJob.join()
            recvJob.join()
        } finally {
            Log.d(TAG, "Disconnected from ${session.pcIp} (${playbackStats(jb)})")
            sendCipher = null
            recvCipher = null
            jitterBuffer = null
            audio.stopPlayback()  // playback thread must be gone before the decoder is freed
            decoder.close()
            isConnected = false
            currentPcIp = ""
            releaseLocks()
            mediaCtrl.updatePlayState(false)
            muteAfterSession(session.pcIdHex)
            listeners.forEach { it.onConnectionChanged(false, "") }
            if (endedByHangUp) listeners.forEach { it.onHungUp() }
        }
    }

    /**
     * The mic must never be live at the start of a session the user didn't expect. Only
     * a locked mic survives, and only when the link was lost (not hung up) and the same
     * PC is back within MIC_RESUME_MS.
     */
    private fun muteAfterSession(pcIdHex: String) {
        val resume = isMicLocked && !endedByHangUp
        micResumePc = if (resume) pcIdHex else null
        micResumeUntilMs = SystemClock.elapsedRealtime() + MIC_RESUME_MS
        setMicLocked(false)
    }

    private fun restoreMicAfterLinkLoss(pcIdHex: String) {
        if (micResumePc == pcIdHex && SystemClock.elapsedRealtime() < micResumeUntilMs) setMicLocked(true)
        micResumePc = null
    }

    // No timeout on the wake lock: serveOnce() always releases it, and a session may last longer than any limit.
    @SuppressLint("WakelockTimeout")
    private fun acquireLocks() {
        runCatching { wifiLocks.forEach { it.acquire() } }.onFailure { Log.w(TAG, "Wi-Fi lock: ${it.message}") }
        runCatching { wakeLock.acquire() }
    }

    private fun releaseLocks() {
        runCatching { wifiLocks.forEach { if (it.isHeld) it.release() } }
        runCatching { if (wakeLock.isHeld) wakeLock.release() }
    }

    private fun playbackStats(jb: JitterBuffer) =
        "received=${jb.received} recovered=${jb.recovered} concealed=${jb.concealed} " +
            "underruns=${jb.underruns} stalls=${jb.stalls} late=${jb.late} trimmed=${jb.trimmed} stretched=${jb.stretched} " +
            "target=${jb.targetDepth * Codec.FRAME_MS}ms decodeErrors=${jb.decodeErrors}"

    // ---------------------------------------------------------------------------
    // Audio loops
    // ---------------------------------------------------------------------------

    /** Tells the PC whether to send its audio: not in Mic-only mode, where it isn't played. */
    private fun sendMediaWanted() = sendControlCommand(Protocol.CMD_MEDIA, if (mode == StreamMode.HEADSET) 1 else 0)

    private fun runSendLoop() {
        sendMediaWanted()
        audio.startCapture()
        val adapter = SendAdapter(MIC_BITRATES)
        val encoder = Codec.Encoder(bitrate = adapter.bitrate)
        var sentCount = 0
        // Audio frames carry their own sequence number, separate from the transport
        // counter (which also numbers control/keepalive packets). It counts captured
        // 10ms frames — muted ones too — so it follows real time and a push-to-talk
        // pause is a seq jump the PC's jitter buffer can tell from network delay.
        var audioSeq = 0
        val history = ArrayDeque<ByteArray>()   // sent frames audioSeq-1, audioSeq-2, ...
        var lastFrameAtMs = 0L
        var lastStatsLog = SystemClock.elapsedRealtime()
        var lastKeepaliveAtMs = SystemClock.elapsedRealtime()
        try {
            while (true) {
                val cipher = sendCipher ?: break
                val pcm = audio.readCapture(50)
                if (pcm != null) {
                    val gotAt = SystemClock.elapsedRealtime()
                    if (lastFrameAtMs != 0L && gotAt - lastFrameAtMs > SEQ_GAP_MS) {
                        // Capture stopped delivering: those frame slots passed unsent.
                        audioSeq += ((gotAt - lastFrameAtMs).toDouble() / Codec.FRAME_MS).roundToInt() - 1
                        history.clear()
                    }
                    lastFrameAtMs = gotAt
                    if (micActive) {
                        try {
                            val opus = encoder.encode(pcm)
                            val frames = ArrayList<ByteArray>(1 + adapter.redundancy).apply {
                                add(opus)
                                for (i in 0 until minOf(adapter.redundancy, history.size)) add(history[i])
                            }
                            sendPacket(cipher, Protocol.TYPE_AUDIO_ANDROID_TO_PC, Protocol.packAudio(audioSeq, frames))
                            history.addFirst(opus)
                            if (history.size > Protocol.MAX_REDUNDANCY) history.removeLast()
                            sentCount++
                        } catch (e: Exception) {
                            history.clear()
                            Log.w(TAG, "Send error: ${e.message}")
                        }
                    } else {
                        history.clear()   // muted frames are not sent, so they can't be repeated either
                    }
                    audioSeq++
                }

                while (true) {
                    val report = pcReports.poll() ?: break
                    val bitrate = adapter.bitrate
                    val hint = adapter.lossHint
                    adapter.onReport(report)
                    if (adapter.bitrate != bitrate) {
                        encoder.setBitrate(adapter.bitrate)
                        Log.i(TAG, "Mic bitrate ${adapter.bitrate / 1000} kbps (PC reports ${"%.1f".format(adapter.peerLoss * 100)}% loss)")
                    }
                    if (adapter.lossHint != hint) encoder.setLossHint(adapter.lossHint)
                }

                val now = SystemClock.elapsedRealtime()
                // Sent regardless of micActive/mute — this is what lets the PC tell a
                // muted-but-alive phone apart from one that actually dropped off.
                if (now - lastKeepaliveAtMs >= KEEPALIVE_INTERVAL_MS) {
                    lastKeepaliveAtMs = now
                    sendControlCommand(Protocol.CMD_KEEPALIVE, 0)
                    sendMediaWanted()
                }

                if (now - lastStatsLog >= 3000) {
                    lastStatsLog = now
                    Log.d(TAG, "Mic send stats: sentToPc=$sentCount micActive=$micActive " +
                        "bitrate=${adapter.bitrate / 1000}k redundancy=${adapter.redundancy} " +
                        "pcLoss=${"%.1f".format(adapter.peerLoss * 100)}%")
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Send loop error: ${e.message}")
        } finally {
            audio.stopCapture()
            encoder.close()
        }
    }

    private fun runRecvLoop() {
        val jb = jitterBuffer ?: return
        val sock = audioSocket ?: return
        if (mode == StreamMode.HEADSET) audio.startPlayback(jb)

        val buf = ByteArray(2048)
        val datagram = DatagramPacket(buf, buf.size)
        sock.soTimeout = Protocol.REPORT_INTERVAL_MS.toInt()
        val meter = linkMeter
        var lastStatsLog = SystemClock.elapsedRealtime()
        var lastRecvAtMs = SystemClock.elapsedRealtime()
        var lastReportAtMs = SystemClock.elapsedRealtime()
        var reportedLate = 0
        var reportedConcealed = 0
        var reportedStalls = 0

        try {
            while (true) {
                if (sendCipher == null) break
                if (SystemClock.elapsedRealtime() - lastRecvAtMs > LIVENESS_TIMEOUT_MS) {
                    Log.w(TAG, "No traffic from PC for ${LIVENESS_TIMEOUT_MS}ms — treating as disconnected")
                    sendCipher = null
                    break
                }
                try {
                    datagram.setLength(buf.size)
                    sock.receive(datagram)
                    if (datagram.address != pcAddr) continue

                    val pkt = Protocol.unpackHeader(buf, datagram.length) ?: continue
                    if (pkt.streamId != theirStreamId) continue
                    if (!replayWindow.check(pkt.counter)) continue
                    val plain = (recvCipher ?: break).decrypt(
                        pkt.streamId, pkt.counter, pkt.type, buf, pkt.payloadOffset, pkt.payloadLength,
                    ) ?: continue
                    // Only authenticated packets may advance the replay window or
                    // count as liveness.
                    replayWindow.commit(pkt.counter)
                    meter.packet(pkt.counter)
                    lastRecvAtMs = SystemClock.elapsedRealtime()

                    when (pkt.type) {
                        Protocol.TYPE_AUDIO_PC_TO_ANDROID -> {
                            if (mode == StreamMode.HEADSET) {  // otherwise not playing, nothing to buffer
                                val frame = Protocol.unpackAudio(plain)
                                if (frame != null) jb.push(frame.seq, frame.frames[0], frame.frames.subList(1, frame.frames.size))
                            }
                        }
                        Protocol.TYPE_CONTROL -> {
                            val (cmd, _) = Protocol.unpackControl(plain)
                            if (cmd == Protocol.CMD_BYE) {
                                Log.d(TAG, "PC said bye")
                                endedByHangUp = true
                                sendCipher = null
                            } else if (cmd == Protocol.CMD_REPORT) {
                                Protocol.unpackReport(plain)?.let { pcReports.add(it) }
                            }
                        }
                    }
                } catch (_: java.net.SocketTimeoutException) {
                    // Poll again
                } catch (e: Exception) {
                    if (sendCipher != null) Log.w(TAG, "Recv error: ${e.message}")
                }

                val now = SystemClock.elapsedRealtime()
                if (now - lastReportAtMs >= Protocol.REPORT_INTERVAL_MS) {
                    lastReportAtMs = now
                    val (loss, burst) = meter.snapshot()
                    val late = jb.late
                    val concealed = jb.concealed
                    val stalls = jb.stalls
                    val cipher = sendCipher
                    if (cipher != null) runCatching {
                        sendPacket(cipher, Protocol.TYPE_CONTROL, Protocol.packReport(Protocol.LinkReport(
                            lossPermille = (loss * 1000).roundToInt(), maxBurst = burst,
                            stalls = stalls - reportedStalls, late = late - reportedLate,
                            concealed = concealed - reportedConcealed, targetMs = jb.targetDepth * Codec.FRAME_MS,
                        )))
                    }
                    reportedLate = late
                    reportedConcealed = concealed
                    reportedStalls = stalls
                }
                if (now - lastStatsLog >= 3000) {
                    lastStatsLog = now
                    Log.d(TAG, "Playback stats: ${playbackStats(jb)}")
                }
            }
        } finally {
            audio.stopPlayback()
        }
    }

    // ---------------------------------------------------------------------------
    // Control
    // ---------------------------------------------------------------------------

    private fun sendPacket(cipher: CryptoEngine.PacketCipher, type: Byte, plain: ByteArray) {
        val counter = sendCounter.getAndIncrement()
        val ct = cipher.encrypt(ourStreamId, counter, type, plain)
        val pkt = Protocol.pack(type, counter, ourStreamId, ct)
        audioSocket?.send(DatagramPacket(pkt, pkt.size, pcAddr, pcAudioPort))
    }

    fun sendControlCommand(cmd: Byte, value: Int) {
        val cipher = sendCipher ?: return
        scope.launch {
            try {
                sendPacket(cipher, Protocol.TYPE_CONTROL, Protocol.packControl(cmd, value))
            } catch (e: Exception) {
                Log.w(TAG, "Control send error: ${e.message}")
            }
        }
    }

    /** Sends a few BYE copies synchronously (UDP; one may be lost). */
    private fun sendBye() {
        val cipher = sendCipher ?: return
        val t = Thread {
            repeat(3) {
                runCatching { sendPacket(cipher, Protocol.TYPE_CONTROL, Protocol.packControl(Protocol.CMD_BYE)) }
            }
        }
        t.start()
        t.join(200)  // network I/O is not allowed on the main thread
    }

    /**
     * Ends the current session (user pressed Disconnect): tells the PC, which then
     * stops auto-reconnecting, and returns the service to waiting for a PC. The
     * service itself keeps running — stopService() wouldn't stop it anyway while
     * MainActivity is still bound to it.
     */
    fun disconnectSession() {
        if (sendCipher == null) return
        sendBye()
        endedByHangUp = true
        sendCipher = null
    }

    /** Revokes every paired PC: each has to go through the pairing-code step again. */
    fun forgetPairedPcs() {
        disconnectSession()
        pairingManager.pairedDevices().forEach { pairingManager.forgetDevice(it.first) }
    }

    fun pairedPcCount(): Int = pairingManager.pairedDevices().size

    // Both synchronized: a press at the very moment the session ends must not turn the mic
    // on after it was muted, or it would be live when the next session starts.

    /** Push-to-talk: [active] while the button is held. Releasing doesn't mute a locked mic. */
    @Synchronized
    fun setTalking(active: Boolean) = setMicActive((active && isConnected) || isMicLocked)

    /** Keeps the mic on until unlocked or the session ends. Does nothing without a session. */
    @Synchronized
    fun setMicLocked(locked: Boolean) {
        isMicLocked = locked && isConnected
        setMicActive(isMicLocked)
    }

    private fun setMicActive(active: Boolean) {
        micActive = active
        mediaCtrl.setMicActive(active)
        updateNotification()
        listeners.forEach { it.onMicChanged() }
        Log.d(TAG, "Mic ${if (active) "ON" else "MUTED"}")
    }

    // ---------------------------------------------------------------------------
    // Headset / Mic-only mode + microphone selection
    // ---------------------------------------------------------------------------

    fun getMode(): StreamMode = mode

    /** Switches Headset <-> Mic-only live, without a reconnect. */
    fun setMode(newMode: StreamMode) {
        if (mode == newMode) return
        mode = newMode
        settingsPrefs.edit().putString(PREF_MODE, newMode.name).apply()

        if (sendCipher != null) {
            sendMediaWanted()
            val jb = jitterBuffer
            if (newMode == StreamMode.HEADSET && jb != null) {
                audio.startPlayback(jb)
            } else if (newMode == StreamMode.MIC_ONLY) {
                audio.stopPlayback()
            }
        }
    }

    fun listInputDevices(): List<AudioDeviceInfo> = audio.listInputDevices()

    /** The saved microphone if it is connected now, else null (system default). */
    fun getPreferredMic(): AudioDeviceInfo? = savedDevice(PREF_MIC, audio.listInputDevices())

    /** Switches the capture microphone live, without a reconnect. Pass null for the system default. */
    fun setPreferredMic(device: AudioDeviceInfo?) {
        audio.setPreferredInputDevice(device)
        settingsPrefs.edit().putString(PREF_MIC, device?.let { SavedDevice(it).encode() }).apply()
    }

    private fun savedDevice(pref: String, available: List<AudioDeviceInfo>): AudioDeviceInfo? {
        val saved = settingsPrefs.getString(pref, null)?.let(SavedDevice::decode) ?: return null
        return available.getOrNull(saved.indexIn(available.map(::SavedDevice)))
    }

    private fun applySavedDevices() {
        audio.setPreferredInputDevice(getPreferredMic())
        audio.setPreferredOutputDevice(getPreferredOutput())
    }

    fun listOutputDevices(): List<AudioDeviceInfo> = audio.listOutputDevices()

    /** The saved speaker if it is connected now, else null (system default). */
    fun getPreferredOutput(): AudioDeviceInfo? = savedDevice(PREF_OUTPUT, audio.listOutputDevices())

    /** Switches the playback output device live, without a reconnect. Pass null for the system default. */
    fun setPreferredOutput(device: AudioDeviceInfo?) {
        audio.setPreferredOutputDevice(device)
        settingsPrefs.edit().putString(PREF_OUTPUT, device?.let { SavedDevice(it).encode() }).apply()
    }

    // ---------------------------------------------------------------------------
    // Connect-request Accept/Reject
    // ---------------------------------------------------------------------------

    private fun handleConnectRequest(name: String, ip: String, idHex: String, code: String) {
        val req = PendingConnectRequest(name, ip, idHex, code)
        pendingRequest = req
        listeners.forEach { it.onPendingRequestChanged(req) }
        showConnectRequestNotification(name, ip, idHex, code)
    }

    /** In-app fallback for when the notification is missed/swiped — mirrors the notification actions. */
    fun acceptPendingRequest() {
        pendingRequest?.let { pairingManager.resolvePending(it.idHex, true); clearPendingRequest(it.idHex) }
    }

    fun rejectPendingRequest() {
        pendingRequest?.let { pairingManager.resolvePending(it.idHex, false); clearPendingRequest(it.idHex) }
    }

    private fun clearPendingRequest(idHex: String) {
        if (pendingRequest?.idHex == idHex) {
            pendingRequest = null
            listeners.forEach { it.onPendingRequestChanged(null) }
        }
        (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).cancel(idHex.hashCode())
    }

    private fun showConnectRequestNotification(name: String, ip: String, idHex: String, code: String) {
        val rejectIntent = Intent(this, StreamService::class.java).apply {
            action = ACTION_CONNECT_REJECT
            putExtra(EXTRA_ID_HEX, idHex)
        }
        // Accepting is deliberately NOT a notification action: trusting a PC is permanent,
        // so it can only be done in the app, on the screen that shows the pairing code.
        val openApp = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val rejectPending = PendingIntent.getService(
            this, ("reject_$idHex").hashCode(), rejectIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val notification = NotificationCompat.Builder(this, CONNECT_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_menu_add)
            .setContentTitle("Connect to $name?")
            .setContentText("Code $code ($ip) — open LANTooth and Accept only if your PC shows the same code")
            .setContentIntent(openApp)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_CALL)
            .setAutoCancel(true)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Reject", rejectPending)
            .build()

        (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).notify(idHex.hashCode(), notification)
    }

    // ---------------------------------------------------------------------------
    // Helpers
    // ---------------------------------------------------------------------------

    private fun setStatus(text: String) {
        statusText = text
        updateNotification()
    }

    private fun updateNotification() {
        if (!scope.isActive) return   // service stopped: don't bring its notification back
        val text = if (micActive) "$statusText · Mic on" else statusText
        val nm = getSystemService(NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(NOTIF_ID, mediaCtrl.buildNotification(CHANNEL_ID, "LANTooth", text).build())
    }

    private fun createNotificationChannel() {
        val channel = NotificationChannel(
            CHANNEL_ID, "LANTooth Stream",
            NotificationManager.IMPORTANCE_LOW,
        ).apply { description = "Active audio streaming" }
        (getSystemService(NOTIFICATION_SERVICE) as NotificationManager)
            .createNotificationChannel(channel)
    }

    private fun createConnectRequestChannel() {
        val channel = NotificationChannel(
            CONNECT_CHANNEL_ID, "LANTooth Connection Requests",
            NotificationManager.IMPORTANCE_HIGH,
        ).apply { description = "Accept or reject a PC trying to connect" }
        (getSystemService(NOTIFICATION_SERVICE) as NotificationManager)
            .createNotificationChannel(channel)
    }
}
