package com.kaxia.cartridge;

import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.util.Base64;
import android.view.View;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

@CapacitorPlugin(name = "DebugBridge")
public class DebugBridgePlugin extends Plugin {

    @PluginMethod
    public void capture(PluginCall call) {
        getActivity().runOnUiThread(() -> {
            try {
                View root = getActivity().getWindow().getDecorView();
                int width = Math.max(1, root.getWidth());
                int height = Math.max(1, root.getHeight());
                Bitmap bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888);
                Canvas canvas = new Canvas(bitmap);
                root.draw(canvas);
                ByteArrayOutputStream output = new ByteArrayOutputStream();
                bitmap.compress(Bitmap.CompressFormat.WEBP, 82, output);
                bitmap.recycle();
                byte[] bytes = output.toByteArray();
                JSObject result = new JSObject();
                result.put("data", "data:image/webp;base64," + Base64.encodeToString(bytes, Base64.NO_WRAP));
                result.put("width", width);
                result.put("height", height);
                call.resolve(result);
            } catch (Exception error) {
                call.reject(error.getMessage() == null ? "截图失败" : error.getMessage());
            }
        });
    }

    @PluginMethod
    public void uploadReport(PluginCall call) {
        String serverUrl = call.getString("serverUrl", "");
        String token = call.getString("token", "");
        String payload = call.getString("payload", "");
        if (serverUrl.isEmpty() || payload.isEmpty()) {
            call.reject("缺少服务地址或调试数据");
            return;
        }
        new Thread(() -> {
            try {
                String base = serverUrl.endsWith("/") ? serverUrl.substring(0, serverUrl.length() - 1) : serverUrl;
                HttpURLConnection connection = (HttpURLConnection) new URL(base + "/api/debug/report").openConnection();
                connection.setRequestMethod("POST");
                connection.setConnectTimeout(30000);
                connection.setReadTimeout(30000);
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                connection.setRequestProperty("Accept", "application/json");
                connection.setRequestProperty("X-Kaxia-Token", token == null ? "" : token);
                byte[] body = payload.getBytes(StandardCharsets.UTF_8);
                connection.setDoOutput(true);
                connection.setFixedLengthStreamingMode(body.length);
                try (OutputStream stream = connection.getOutputStream()) {
                    stream.write(body);
                }
                int status = connection.getResponseCode();
                String text = read(status >= 400 ? connection.getErrorStream() : connection.getInputStream());
                connection.disconnect();
                if (status < 200 || status >= 300) {
                    call.reject(text.isEmpty() ? "上传失败：" + status : text);
                    return;
                }
                call.resolve(new JSObject(text.isEmpty() ? "{}" : text));
            } catch (Exception error) {
                call.reject(error.getMessage() == null ? "上传调试报告失败" : error.getMessage());
            }
        }).start();
    }

    private String read(InputStream stream) throws Exception {
        if (stream == null) return "";
        try (BufferedInputStream input = new BufferedInputStream(stream);
             ByteArrayOutputStream output = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            int count;
            while ((count = input.read(buffer)) >= 0) output.write(buffer, 0, count);
            return output.toString(StandardCharsets.UTF_8.name());
        }
    }
}
