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
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

public class MainActivity extends Activity {

    private static final String APP_ASSET_URL = "file:///android_asset/index.html";
    private static final int DARK_BG_COLOR = Color.parseColor("#0b132b");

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
        if (webView != null) {
            webView.loadUrl("about:blank");
            webView.stopLoading();
            webView.setWebViewClient(null);
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
