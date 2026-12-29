package com.formosa.monitorrio;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.Window;
import android.view.WindowInsetsController;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.Charset;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

public class MainActivity extends Activity {

    private static final String APP_ASSET_URL = "file:///android_asset/index.html";
    private static final int DARK_BG_COLOR = Color.parseColor("#080d16");
    private static final String JS_BRIDGE_NAME = "RioNative";
    private static final String USER_AGENT_BROWSER =
            "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
                    + "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36";

    private static final String[] PREFECTURA_URLS = new String[]{
            "https://contenidosweb.prefecturanaval.gob.ar/alturas/",
            "https://www.prefecturanaval.gob.ar/alturas/"
    };

    private static final String[][] HISTORICO_URLS = new String[][]{
            {"formosa", "https://contenidosweb.prefecturanaval.gob.ar/alturas/?page=historico&tiempo=7&id=510"},
            {"pilcomayo", "https://contenidosweb.prefecturanaval.gob.ar/alturas/?page=historico&tiempo=7&id=490"},
            {"bermejo", "https://contenidosweb.prefecturanaval.gob.ar/alturas/?page=historico&tiempo=7&id=520"}
    };

    private static final int CONNECT_TIMEOUT_MS = 10000;
    private static final int READ_TIMEOUT_MS = 15000;
    private static final int MAX_RESPONSE_BYTES = 1024 * 1024;

    private final AtomicBoolean fetchInProgress = new AtomicBoolean(false);
    private volatile boolean isDestroyed = false;
    private WebView webView;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        configurarBarrasDelSistema();

        webView = new WebView(this);
        webView.setBackgroundColor(DARK_BG_COLOR);
        webView.setVerticalScrollBarEnabled(false);
        webView.setHorizontalScrollBarEnabled(false);
        webView.setOverScrollMode(View.OVER_SCROLL_IF_CONTENT_SCROLLS);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setCacheMode(WebSettings.LOAD_NO_CACHE);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(true);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        settings.setSupportMultipleWindows(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);

        webView.addJavascriptInterface(new RioNativeBridge(), JS_BRIDGE_NAME);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                return manejarNavegacion(uri);
            }

            @SuppressWarnings("deprecation")
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                if (url == null) {
                    return false;
                }
                return manejarNavegacion(Uri.parse(url));
            }
        });

        setContentView(webView);

        // Limpia caché vieja de sesiones previas y carga la pantalla local.
        webView.clearCache(true);
        webView.loadUrl(APP_ASSET_URL);
    }

    private final class RioNativeBridge {
        @JavascriptInterface
        public void fetchRiverHeightsAsync() {
            if (isDestroyed || !fetchInProgress.compareAndSet(false, true)) {
                return;
            }
            new Thread(new Runnable() {
                @Override
                public void run() {
                    JSONObject payload = new JSONObject();
                    Map<String, String> cookieJar = new LinkedHashMap<String, String>();
                    try {
                        // 1) Descargar primero la tabla principal para obtener cookies de sesión.
                        boolean tablaOk = false;
                        String ultimoError = "Sin respuesta de Prefectura Naval";
                        for (String urlStr : PREFECTURA_URLS) {
                            if (isDestroyed) {
                                return;
                            }
                            try {
                                String html = descargarHtml(urlStr, cookieJar);
                                if (html != null && html.length() > 200) {
                                    payload.put("ok", true);
                                    payload.put("url", urlStr);
                                    payload.put("html", html);
                                    tablaOk = true;
                                    break;
                                }
                                ultimoError = "Respuesta vacía desde " + urlStr;
                            } catch (Exception exc) {
                                String msg = exc.getMessage();
                                ultimoError = (msg != null && !msg.isEmpty())
                                        ? exc.getClass().getSimpleName() + ": " + msg
                                        : exc.getClass().getSimpleName();
                            }
                        }
                        if (!tablaOk) {
                            payload.put("ok", false);
                            payload.put("error", ultimoError);
                        }

                        // 2) Descargar los 3 históricos en orden usando las cookies de sesión (evita bloqueos por ráfaga).
                        JSONObject historicosObj = new JSONObject();
                        for (int i = 0; i < HISTORICO_URLS.length; i++) {
                            if (isDestroyed) {
                                return;
                            }
                            final String clave = HISTORICO_URLS[i][0];
                            final String histUrl = HISTORICO_URLS[i][1];
                            JSONObject h = new JSONObject();
                            h.put("url", histUrl);
                            boolean histOk = false;
                            String histErr = "Respuesta vacía";
                            for (int intento = 0; intento < 2 && !histOk && !isDestroyed; intento++) {
                                try {
                                    if (intento > 0) {
                                        try {
                                            Thread.sleep(350);
                                        } catch (InterruptedException ignored) {
                                            break;
                                        }
                                    }
                                    String html = descargarHtml(histUrl, cookieJar);
                                    if (html != null && html.length() > 150) {
                                        h.put("ok", true);
                                        h.put("html", html);
                                        payload.put("ok", true);
                                        histOk = true;
                                    } else {
                                        histErr = "Respuesta vacía";
                                    }
                                } catch (Exception exc) {
                                    String msg = exc.getMessage();
                                    histErr = (msg != null && !msg.isEmpty()) ? msg : exc.getClass().getSimpleName();
                                }
                            }
                            if (!histOk) {
                                h.put("ok", false);
                                h.put("error", histErr);
                            }
                            historicosObj.put(clave, h);
                            try {
                                Thread.sleep(120);
                            } catch (InterruptedException ignored) {
                                // Continuar
                            }
                        }
                        payload.put("historicos", historicosObj);
                    } catch (Exception exc) {
                        try {
                            payload.put("ok", false);
                            payload.put("error", exc.getClass().getSimpleName());
                        } catch (Exception ignored) {
                            // Sin acción adicional
                        }
                    } finally {
                        fetchInProgress.set(false);
                    }

                    enviarResultadoAWebView(payload.toString());
                }
            }).start();
        }
    }

    private String descargarHtml(String urlInicial, Map<String, String> cookieJar) throws Exception {
        String urlActual = urlInicial;
        for (int saltos = 0; saltos < 4; saltos++) {
            HttpURLConnection conn = null;
            try {
                URL url = new URL(urlActual);
                if (!"https".equalsIgnoreCase(url.getProtocol())) {
                    throw new SecurityException("Solo se permiten conexiones HTTPS");
                }
                conn = (HttpURLConnection) url.openConnection();
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(CONNECT_TIMEOUT_MS);
                conn.setReadTimeout(READ_TIMEOUT_MS);
                conn.setInstanceFollowRedirects(false);
                conn.setUseCaches(false);
                conn.setRequestProperty("User-Agent", USER_AGENT_BROWSER);
                conn.setRequestProperty("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8");
                conn.setRequestProperty("Accept-Language", "es-AR,es;q=0.9,en;q=0.7");
                conn.setRequestProperty("Referer", "https://contenidosweb.prefecturanaval.gob.ar/alturas/");
                conn.setRequestProperty("Cache-Control", "no-cache");
                if (cookieJar != null && !cookieJar.isEmpty()) {
                    conn.setRequestProperty("Cookie", construirHeaderCookie(cookieJar));
                }

                int code = conn.getResponseCode();
                guardarCookies(conn, cookieJar);
                if (code == HttpURLConnection.HTTP_MOVED_PERM
                        || code == HttpURLConnection.HTTP_MOVED_TEMP
                        || code == HttpURLConnection.HTTP_SEE_OTHER
                        || code == 307
                        || code == 308) {
                    String location = conn.getHeaderField("Location");
                    if (location == null || location.trim().isEmpty()) {
                        throw new Exception("Redirección vacía (HTTP " + code + ")");
                    }
                    URL siguiente = new URL(url, location);
                    if (!"https".equalsIgnoreCase(siguiente.getProtocol())) {
                        throw new SecurityException("Redirección no HTTPS bloqueada");
                    }
                    urlActual = siguiente.toString();
                    continue;
                }

                if (code < 200 || code >= 300) {
                    throw new Exception("HTTP " + code);
                }

                byte[] bytes = leerBytesLimitados(conn.getInputStream(), MAX_RESPONSE_BYTES);
                return decodificarHtml(bytes, conn.getContentType());
            } finally {
                if (conn != null) {
                    conn.disconnect();
                }
            }
        }
        throw new Exception("Demasiadas redirecciones");
    }

    private void guardarCookies(HttpURLConnection conn, Map<String, String> cookieJar) {
        if (conn == null || cookieJar == null) {
            return;
        }
        Map<String, List<String>> headers = conn.getHeaderFields();
        if (headers == null) {
            return;
        }
        for (Map.Entry<String, List<String>> entry : headers.entrySet()) {
            if (entry.getKey() == null || !entry.getKey().equalsIgnoreCase("Set-Cookie")) {
                continue;
            }
            List<String> values = entry.getValue();
            if (values == null) {
                continue;
            }
            for (String raw : values) {
                if (raw == null) {
                    continue;
                }
                int semi = raw.indexOf(';');
                String pair = semi >= 0 ? raw.substring(0, semi).trim() : raw.trim();
                int eq = pair.indexOf('=');
                if (eq > 0) {
                    cookieJar.put(pair.substring(0, eq).trim(), pair.substring(eq + 1).trim());
                }
            }
        }
    }

    private String construirHeaderCookie(Map<String, String> cookieJar) {
        StringBuilder sb = new StringBuilder();
        for (Map.Entry<String, String> entry : cookieJar.entrySet()) {
            if (sb.length() > 0) {
                sb.append("; ");
            }
            sb.append(entry.getKey()).append('=').append(entry.getValue());
        }
        return sb.toString();
    }

    private byte[] leerBytesLimitados(InputStream is, int maxBytes) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buffer = new byte[8192];
        int total = 0;
        int n;
        try {
            while ((n = is.read(buffer)) != -1) {
                total += n;
                if (total > maxBytes) {
                    int restante = n - (total - maxBytes);
                    if (restante > 0) {
                        out.write(buffer, 0, restante);
                    }
                    break;
                }
                out.write(buffer, 0, n);
            }
        } finally {
            is.close();
        }
        return out.toByteArray();
    }

    private String decodificarHtml(byte[] bytes, String contentType) {
        if (bytes == null || bytes.length == 0) {
            return "";
        }
        if (contentType != null) {
            String lower = contentType.toLowerCase(Locale.US);
            int idx = lower.indexOf("charset=");
            if (idx != -1) {
                String csName = lower.substring(idx + 8).trim();
                int end = csName.indexOf(';');
                if (end != -1) {
                    csName = csName.substring(0, end).trim();
                }
                csName = csName.replace("\"", "").replace("'", "");
                try {
                    return new String(bytes, Charset.forName(csName));
                } catch (Exception ignored) {
                    // Continuar con autodetección UTF-8 / ISO-8859-1
                }
            }
        }
        String utf8 = new String(bytes, StandardCharsets.UTF_8);
        if (utf8.indexOf('\uFFFD') != -1) {
            return new String(bytes, StandardCharsets.ISO_8859_1);
        }
        return utf8;
    }

    private void enviarResultadoAWebView(final String jsonPayload) {
        if (isDestroyed || webView == null) {
            return;
        }
        final String seguro = jsonPayload
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029");
        final String js = "if (window.__onNativePrefectura) { window.__onNativePrefectura(" + seguro + "); }";
        webView.post(new Runnable() {
            @Override
            public void run() {
                if (!isDestroyed && webView != null) {
                    webView.evaluateJavascript(js, null);
                }
            }
        });
    }

    private boolean manejarNavegacion(Uri uri) {
        if (uri == null) {
            return false;
        }
        String urlCompleta = uri.toString();
        if (urlCompleta.startsWith("file:///android_asset/")) {
            return false;
        }

        // Enlaces externos (ej. Google Flood Hub) se abren en el navegador del teléfono.
        String esquema = uri.getScheme();
        if ("https".equalsIgnoreCase(esquema)
                || "http".equalsIgnoreCase(esquema)
                || "mailto".equalsIgnoreCase(esquema)
                || "tel".equalsIgnoreCase(esquema)) {
            Intent intent = new Intent(Intent.ACTION_VIEW, uri);
            intent.addCategory(Intent.CATEGORY_BROWSABLE);
            try {
                startActivity(intent);
            } catch (ActivityNotFoundException ignored) {
                // El dispositivo no tiene navegador instalado para abrir el enlace.
            }
            return true;
        }
        return false;
    }

    @SuppressWarnings("deprecation")
    private void configurarBarrasDelSistema() {
        Window window = getWindow();
        if (window == null) {
            return;
        }
        window.setStatusBarColor(DARK_BG_COLOR);
        window.setNavigationBarColor(DARK_BG_COLOR);
        window.getDecorView().setBackgroundColor(DARK_BG_COLOR);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            WindowInsetsController controller = window.getInsetsController();
            if (controller != null) {
                controller.setSystemBarsAppearance(
                        0,
                        WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                                | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
                );
            }
        }
    }

    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null) {
            webView.onResume();
        }
    }

    @Override
    protected void onPause() {
        if (webView != null) {
            webView.onPause();
        }
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        isDestroyed = true;
        if (webView != null) {
            webView.removeJavascriptInterface(JS_BRIDGE_NAME);
            webView.loadUrl("about:blank");
            webView.stopLoading();
            webView.setWebViewClient(null);
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
