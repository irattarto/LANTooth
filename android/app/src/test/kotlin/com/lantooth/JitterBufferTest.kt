package com.lantooth

import android.media.AudioDeviceInfo
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class JitterBufferTest {
    /** Each "encoded" frame is one byte; it decodes to a loud constant frame of that value * 1000. */
    private class FakeDecoder(private val loud: Boolean) : FrameDecoder {
        override val channels = 1
        override val silence = ShortArray(Codec.FRAME_SAMPLES)
        override fun decode(opus: ByteArray) =
            if (loud) ShortArray(Codec.FRAME_SAMPLES) { (opus[0] * 1000).toShort() } else silence
        override fun conceal() = silence
    }

    private class Run(val buffer: JitterBuffer, val played: List<ShortArray>)

    /** An hour-long stream in simulated time; pc jitter_buffer.py fed the same way gives the same counters. */
    private fun simulate(driftPpm: Int, jitterUs: Int, loseEvery: Int, ticks: Int = 360_000, loud: Boolean = false): Run {
        var now = 0.0
        val jb = JitterBuffer(FakeDecoder(loud)) { now }
        val period = 0.01 * (1 + driftPpm * 1e-6)
        var seq = 0L
        var arrival = 0.0
        val played = ArrayList<ShortArray>()
        for (k in 0 until ticks) {
            val tick = k * 0.01 + 0.005
            while (arrival <= tick) {
                now = arrival
                if (loseEvery == 0 || seq % loseEvery != 0L) jb.push(seq, byteArrayOf((seq % 20 + 1).toByte()))
                seq++
                arrival = seq * period + (seq * 7919 % 1000) * jitterUs * 1e-9
            }
            now = tick
            val pcm = jb.popPcm()
            if (loud) played.add(pcm)
        }
        return Run(jb, played)
    }

    private fun counters(driftPpm: Int, jitterUs: Int, loseEvery: Int) = simulate(driftPpm, jitterUs, loseEvery).buffer.run {
        listOf(underruns, stalls, concealed, trimmed, stretched, late, targetDepth)
    }

    @Test
    fun behavesLikeThePcBuffer() {
        assertEquals(listOf(0, 0, 0, 0, 16, 0, 2), counters(50, 2000, 0))
        assertEquals(listOf(0, 0, 0, 18, 0, 0, 2), counters(-50, 2000, 0))
        assertEquals(listOf(0, 0, 0, 0, 34, 0, 3), counters(100, 12000, 0))
        assertEquals(listOf(0, 0, 720, 35, 0, 0, 3), counters(-100, 12000, 500))
        assertEquals(listOf(0, 0, 3711, 0, 0, 0, 4), counters(0, 30000, 97))
    }

    /** A slower sender: blended frames are added, and every real frame is still played, in order. */
    @Test
    fun stretchLosesNothing() {
        val run = simulate(driftPpm = 100, jitterUs = 2000, loseEvery = 0, ticks = 100_000, loud = true)
        assertTrue(run.buffer.stretched > 0)
        assertEquals(0, run.buffer.underruns)
        // Constant frames are the real ones; blends (and the first faded-in frame) are not constant.
        val real = run.played.filter { it.first() == it.last() && it.first() != 0.toShort() }.map { it.first() / 1000 }
        for (i in 1 until real.size) assertEquals("after frame $i", real[i - 1] % 20 + 1, real[i])
        val blends = run.played.dropWhile { it.last() == 0.toShort() }.drop(1).count { it.first() != it.last() }
        assertEquals(run.buffer.stretched, blends)
    }

    @Test
    fun savedDeviceIsFoundAgain() {
        val mic = AudioDeviceInfo.TYPE_BUILTIN_MIC
        val usb = AudioDeviceInfo.TYPE_USB_HEADSET
        val back = SavedDevice(mic, "back", "Phone")
        val headset = SavedDevice(usb, "card=2;device=0", "Headset")
        assertEquals(back, SavedDevice.decode(back.encode()))
        assertEquals(headset, SavedDevice.decode(headset.encode()))
        assertNull(SavedDevice.decode("12"))
        // Built-in mics: the exact one or none. USB: the same device on another port counts.
        assertEquals(1, back.indexIn(listOf(SavedDevice(mic, "bottom", "Phone"), back)))
        assertEquals(-1, back.indexIn(listOf(SavedDevice(mic, "bottom", "Phone"))))
        assertEquals(1, headset.indexIn(listOf(back, SavedDevice(usb, "card=1;device=0", "Headset"))))
        assertEquals(-1, headset.indexIn(listOf(back, SavedDevice(usb, "card=1;device=0", "Other"))))
    }

    @Test
    fun mediaCommandMatchesPc() {
        assertArrayEquals(byteArrayOf(0x0D, 0, 1), Protocol.packControl(Protocol.CMD_MEDIA, 1))
    }
}
