package com.lantooth

import android.Manifest
import android.content.ComponentName
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.lantooth.databinding.ActivityMainBinding
import java.net.NetworkInterface

private const val PREF_ASKED_NOTIFICATIONS = "asked_notifications"

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private var streamService: StreamService? = null
    private var serviceBound = false

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) {
        // Only the microphone is essential (the service can't run without it).
        if (!isGranted(Manifest.permission.RECORD_AUDIO)) {
            binding.tvStatus.text = "Microphone permission required"
            return@registerForActivityResult
        }
        if (missingNotifications()) {
            Toast.makeText(this, "Notifications are off: pairing requests and media buttons only show inside the app.",
                Toast.LENGTH_LONG).show()
        }
        startAndBindService()
    }

    private val serviceListener = object : StreamService.Listener {
        override fun onConnectionChanged(connected: Boolean, pcIp: String) = runOnUiThread {
            updateUi(connected, pcIp)
            if (connected) openControlScreen(pcIp)
        }
        override fun onPendingRequestChanged(request: PendingConnectRequest?) = runOnUiThread {
            // Posted from another thread: show what is pending now, not what was then.
            updatePendingRequestUi(streamService?.pendingRequest)
        }
    }

    // Keeps the IP address shown on screen right when the phone changes networks.
    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) = runOnUiThread { showIps() }
        override fun onLost(network: Network) = runOnUiThread { showIps() }
    }

    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            val svc = (binder as StreamService.LocalBinder).getService()
            streamService = svc
            serviceBound = true

            svc.addListener(serviceListener)
            // Reflect current state immediately
            updateUi(svc.isConnected, svc.currentPcIp)
            updatePendingRequestUi(svc.pendingRequest)
            if (svc.isConnected) openControlScreen(svc.currentPcIp)

            binding.btnAcceptRequest.setOnClickListener { streamService?.acceptPendingRequest() }
            binding.btnRejectRequest.setOnClickListener { streamService?.rejectPendingRequest() }

            binding.btnToggleService.text = "Stop Service"

            binding.btnForgetPcs.setOnClickListener {
                val n = svc.pairedPcCount()
                androidx.appcompat.app.AlertDialog.Builder(this@MainActivity)
                    .setTitle("Forget paired PCs?")
                    .setMessage("$n paired PC(s) will be removed and must be paired again with a new code.")
                    .setPositiveButton("Forget") { _, _ -> svc.forgetPairedPcs() }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }

        override fun onServiceDisconnected(name: ComponentName) {
            streamService = null
            serviceBound = false
            binding.btnToggleService.text = "Start Service"
            binding.tvStatus.text = "Service stopped"
            updatePendingRequestUi(null)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)
        binding.root.padForSystemBars()

        binding.tvTitle.text = "${getString(R.string.app_name)} ${BuildConfig.VERSION_NAME}"
        getSystemService(ConnectivityManager::class.java).registerDefaultNetworkCallback(networkCallback)

        binding.btnLicenses.setOnClickListener { showLicenses() }

        binding.btnToggleService.setOnClickListener {
            if (serviceBound) {
                streamService?.removeListener(serviceListener)
                stopService(Intent(this, StreamService::class.java))
                unbindService(connection)
                streamService = null
                serviceBound = false
                binding.btnToggleService.text = "Start Service"
                binding.tvStatus.text = "Service stopped"
                updatePendingRequestUi(null)
            } else {
                checkPermissionsAndStart()
            }
        }

        // Auto-start on first launch
        if (!serviceBound) checkPermissionsAndStart()
    }

    override fun onResume() {
        super.onResume()
        showIps()   // also covers changes the callback doesn't see, like the phone's own hotspot
    }

    override fun onDestroy() {
        super.onDestroy()
        // The service outlives this Activity — don't leave it holding callbacks
        // that reference (and leak) a destroyed Activity.
        streamService?.removeListener(serviceListener)
        getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(networkCallback)
        if (serviceBound) {
            runCatching { unbindService(connection) }
            serviceBound = false
        }
    }

    // ---------------------------------------------------------------------------

    private fun checkPermissionsAndStart() {
        val prefs = getPreferences(MODE_PRIVATE)
        val missing = buildList {
            if (!isGranted(Manifest.permission.RECORD_AUDIO)) add(Manifest.permission.RECORD_AUDIO)
            // Asked once; refusing it is fine.
            if (missingNotifications() && !prefs.getBoolean(PREF_ASKED_NOTIFICATIONS, false)) {
                add(Manifest.permission.POST_NOTIFICATIONS)
                prefs.edit().putBoolean(PREF_ASKED_NOTIFICATIONS, true).apply()
            }
        }
        if (missing.isEmpty()) startAndBindService()
        else permissionLauncher.launch(missing.toTypedArray())
    }

    private fun isGranted(permission: String) =
        ContextCompat.checkSelfPermission(this, permission) == PackageManager.PERMISSION_GRANTED

    private fun missingNotifications() = Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
        !isGranted(Manifest.permission.POST_NOTIFICATIONS)

    private fun showIps() {
        binding.tvIps.text = localIps().joinToString("\n")
    }

    private fun showLicenses() {
        val text = assets.open("THIRD-PARTY-NOTICES.txt").bufferedReader().use { it.readText() }
        androidx.appcompat.app.AlertDialog.Builder(this)
            .setTitle("Open-source licences")
            .setMessage(text)
            .setPositiveButton("Close", null)
            .show()
    }

    private fun startAndBindService() {
        startForegroundService(Intent(this, StreamService::class.java))
        bindService(Intent(this, StreamService::class.java), connection, BIND_AUTO_CREATE)
    }

    private fun updateUi(connected: Boolean, pcIp: String) {
        binding.tvStatus.text = if (connected) "Connected: $pcIp" else "Waiting for PC…"
        binding.tvStatus.setTextColor(
            ContextCompat.getColor(
                this,
                if (connected) R.color.status_connected else R.color.brand_on_primary_container,
            )
        )
    }

    private fun updatePendingRequestUi(req: PendingConnectRequest?) {
        // On a small screen the request needs the room, and nothing may cover its buttons.
        binding.statusCard.visibility = if (req == null) android.view.View.VISIBLE else android.view.View.GONE
        for (b in listOf(binding.btnForgetPcs, binding.btnLicenses)) {
            b.visibility = if (req == null) android.view.View.VISIBLE else android.view.View.INVISIBLE
        }
        if (req == null) {
            binding.pendingRequestGroup.visibility = android.view.View.GONE
        } else {
            binding.tvPendingRequest.text = "${req.name} (${req.ip}) wants to connect\n\nCode: ${req.code}\nAccept only if your PC shows the same code."
            binding.pendingRequestGroup.visibility = android.view.View.VISIBLE
        }
    }

    private fun openControlScreen(pcIp: String) {
        startActivity(Intent(this, ControlActivity::class.java).apply {
            putExtra("pc_ip", pcIp)
        })
    }

    private fun localIps(): List<String> {
        val ips = mutableListOf<String>()
        try {
            for (iface in NetworkInterface.getNetworkInterfaces()) {
                if (!iface.isUp || iface.isLoopback) continue
                for (addr in iface.inetAddresses) {
                    if (addr.isLoopbackAddress || addr.hostAddress?.contains(':') == true) continue
                    ips.add(addr.hostAddress ?: continue)
                }
            }
        } catch (_: Exception) {}
        return ips.ifEmpty { listOf("(unknown)") }
    }
}
