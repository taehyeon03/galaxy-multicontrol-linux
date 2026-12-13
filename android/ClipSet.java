// Sets the tablet clipboard from stdin (UTF-8 text). Runs as the adb shell user
// through app_process, so nothing is installed on the tablet:
//   CLASSPATH=/data/local/tmp/gmc-clip.dex app_process / ClipSet < text
// Build: android/build.sh (javac + d8 against the SDK android.jar).
import android.content.ClipData;
import android.os.IBinder;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.lang.reflect.Method;

public class ClipSet {
    public static void main(String[] args) throws Exception {
        InputStream in = System.in;
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        for (int n; (n = in.read(buf)) > 0; ) bos.write(buf, 0, n);
        String text = new String(bos.toByteArray(), "UTF-8");

        IBinder binder = (IBinder) Class.forName("android.os.ServiceManager")
                .getMethod("getService", String.class).invoke(null, "clipboard");
        Object cb = Class.forName("android.content.IClipboard$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, binder);
        ClipData clip = ClipData.newPlainText(args.length > 0 ? args[0] : "laptop", text);

        // setPrimaryClip's signature differs between releases:
        // (ClipData, String pkg[, String attributionTag], int userId[, int deviceId])
        Method best = null;
        for (Method m : cb.getClass().getMethods())
            if (m.getName().equals("setPrimaryClip")
                    && (best == null || m.getParameterTypes().length > best.getParameterTypes().length))
                best = m;
        if (best == null) throw new RuntimeException("setPrimaryClip not found");
        Class<?>[] types = best.getParameterTypes();
        Object[] call = new Object[types.length];
        boolean pkg = false;
        for (int i = 0; i < types.length; i++) {
            if (types[i] == ClipData.class) call[i] = clip;
            else if (types[i] == String.class) { call[i] = pkg ? null : "com.android.shell"; pkg = true; }
            else if (types[i] == int.class) call[i] = 0;
        }
        best.invoke(cb, call);
        System.out.println("ok " + text.length());
    }
}
