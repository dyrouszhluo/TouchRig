package dev.apploop.dx;

import android.app.Activity;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Process;
import android.os.SystemClock;
import android.widget.Button;

public final class ProbeActivity extends Activity {
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        String component = getIntent().getComponent().getShortClassName();
        Button probe = new Button(this);
        probe.setText("TouchRig diagnostics fixture");
        setContentView(probe);
        Handler main = new Handler(Looper.getMainLooper());

        switch (component) {
            case ".JavaCrash":
                main.postDelayed(() -> {
                    throw new IllegalStateException("synthetic-crash-message-to-be-redacted");
                }, 1500);
                break;
            case ".NativeCrash":
                main.postDelayed(() -> Process.sendSignal(Process.myPid(), 6), 1500);
                break;
            case ".AnrProbe":
                main.postDelayed(() -> SystemClock.sleep(20_000), 1500);
                break;
            default:
                break;
        }
    }
}
