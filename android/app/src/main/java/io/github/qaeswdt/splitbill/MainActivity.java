package io.github.qaeswdt.splitbill;

import android.app.Activity;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.Html;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

/**
 * 整個 App 只有一個畫面：用 WebView 打開手機上 Python 跑的記帳網頁版。
 * 記帳邏輯、介面都跟電腦版共用同一份程式碼（splitbill 套件 + static/index.html）。
 */
public class MainActivity extends Activity {
    private static final int BG = 0xFF0F1115;  // 跟網頁深色背景同色
    private WebView web;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);  // 網頁用 sessionStorage 記住存取金鑰
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        // 讓網頁的 confirm() 確認視窗正常跳出（沒有這行，所有確認都會被當成「取消」）
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                // 只允許在本機記帳網頁內切換，其他網址一律不開
                Uri u = request.getUrl();
                return !"127.0.0.1".equals(u.getHost());
            }
        });
        web.setBackgroundColor(BG);

        // 讓畫面避開上方狀態列、下方導覽列和鍵盤：外面包一層，依系統列的高度留白。
        // Android 15 起 App 一律畫到螢幕邊緣，不處理的話最上面一排會被狀態列蓋住。
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        root.addView(web, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets b = insets.getInsets(
                        WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout()
                                | WindowInsets.Type.ime());
                v.setPadding(b.left, b.top, b.right, b.bottom);
            } else {
                v.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                        insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            }
            return insets;
        });
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
        } else {
            root.setSystemUiVisibility(View.SYSTEM_UI_FLAG_LAYOUT_STABLE | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN);
        }
        if (Build.VERSION.SDK_INT < 35) {
            getWindow().setStatusBarColor(Color.TRANSPARENT);
            getWindow().setNavigationBarColor(BG);
        }
        setContentView(root);
        root.requestApplyInsets();
        web.loadDataWithBaseURL(null, page("啟動中…（第一次開啟需要幾秒鐘）"), "text/html", "utf-8", null);

        final Handler main = new Handler(Looper.getMainLooper());
        final String filesDir = getFilesDir().getAbsolutePath();
        new Thread(() -> {
            String url = null;
            String error = null;
            try {
                if (!Python.isStarted()) {
                    Python.start(new AndroidPlatform(getApplicationContext()));
                }
                PyObject mod = Python.getInstance().getModule("android_entry");
                url = mod.callAttr("start", filesDir).toString();
            } catch (Throwable t) {
                error = String.valueOf(t.getMessage());
            }
            final String fUrl = url;
            final String fErr = error;
            main.post(() -> {
                if (fUrl != null) {
                    web.loadUrl(fUrl);
                } else {
                    web.loadDataWithBaseURL(null, page("無法啟動：" + Html.escapeHtml(fErr)), "text/html", "utf-8", null);
                }
            });
        }).start();
    }

    private static String page(String msg) {
        return "<html><body style='font-family:sans-serif;padding:24px;background:#0f1115;color:#e6e9ef'><p>"
                + msg + "</p></body></html>";
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            web.destroy();
        }
        super.onDestroy();
    }
}
