package bot.avibe.android

import android.app.Activity
import android.app.Instrumentation
import android.os.Bundle
import computer.iroh.EndpointId
import computer.iroh.IrohAndroid

class IrohProbe : Instrumentation() {
    override fun onCreate(arguments: Bundle?) {
        super.onCreate(arguments)
        start()
    }

    override fun onStart() {
        IrohAndroid.installAndroidContext(targetContext.applicationContext)
        // RFC 8032 test vector 1 public key. No endpoint or socket is created.
        val publicKey = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        EndpointId.fromString(publicKey).use { id ->
            check(id.toString() == publicKey)
        }
        finish(Activity.RESULT_OK, Bundle().apply { putString("iroh", "context and endpoint ID OK") })
    }
}
