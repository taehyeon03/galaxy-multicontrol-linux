// Sets the tablet clipboard. Runs as the adb shell user through app_process, so
// nothing is installed on the tablet:
//   CLASSPATH=/data/local/tmp/gmc-clip.dex app_process / ClipSet LABEL < text
//   CLASSPATH=/data/local/tmp/gmc-clip.dex app_process / ClipSet LABEL URI MIME
// (the second form puts a content:// URI, e.g. an image in MediaStore, in the clip)
// Build: android/build.sh (javac + d8 against the SDK android.jar).
import android.content.ClipData;
import android.content.ClipDescription;
import android.net.Uri;
import android.os.IBinder;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.lang.reflect.Method;

public class ClipSet {
    public static void main(String[] args) throws Exception {
        String label = args.length > 0 ? args[0] : "laptop";
        ClipData clip;
        String what;
        if (args.length >= 3) {
            clip = new ClipData(new ClipDescription(label, new String[]{args[2]}),
                    new ClipData.Item(Uri.parse(args[1])));
            what = args[1];
        } else {
            String text = readStdin();
            clip = ClipData.newPlainText(label, text);
            what = String.valueOf(text.length());
        }
        setClip(clip);
        System.out.println("ok " + what);
    }

    static String readStdin() throws Exception {
        InputStream in = System.in;
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        for (int n; (n = in.read(buf)) > 0; ) bos.write(buf, 0, n);
        return new String(bos.toByteArray(), "UTF-8");
    }

    static void setClip(ClipData clip) throws Exception {
        IBinder binder = (IBinder) Class.forName("android.os.ServiceManager")
                .getMethod("getService", String.class).invoke(null, "clipboard");
        Object cb = Class.forName("android.content.IClipboard$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, binder);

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
    }
}
