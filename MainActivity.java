package com.ogimidas.hissebot;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

public class MainActivity extends Activity {
    private static final int FILE_CHOOSER_REQ = 1001;
    private WebView webView;
    private ValueCallback<Uri[]> filePathCallback;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(this));
        }
        Python py = Python.getInstance();
        PyObject launcher = py.getModule("android_launcher");
        launcher.callAttr("start_bot_server", getFilesDir().getAbsolutePath(), 8785);

        webView = new WebView(this);
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setAllowFileAccess(true);
        ws.setDatabaseEnabled(true);
        ws.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        webView.setWebViewClient(new WebViewClient());
        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> filePathCb, FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = filePathCb;
                try {
                    startActivityForResult(params.createIntent(), FILE_CHOOSER_REQ);
                } catch (Exception e) {
                    filePathCallback = null;
                    return false;
                }
                return true;
            }
        });

        setContentView(webView);

        String bootHtml = "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            + "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            + "<style>body{font-family:sans-serif;background:#0b1324;color:#f8fafc;margin:0;height:100vh;"
            + "display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:20px;}"
            + ".spin{width:44px;height:44px;border:4px solid rgba(255,255,255,0.15);border-top-color:#38bdf8;"
            + "border-radius:50%;animation:sp 0.9s linear infinite;margin-bottom:16px;}"
            + "@keyframes sp{to{transform:rotate(360deg);}}"
            + "h2{color:#38bdf8;margin:0 0 8px;}p{font-size:13px;color:#94a3b8;}</style></head>"
            + "<body><div class='spin'></div><h2>OgiMidasHisseBot</h2>"
            + "<p>Borsa &amp; Fon bot motoru ve ajanlar başlatılıyor...</p>"
            + "<script>"
            + "async function waitReady(){"
            + "  try{const r=await fetch('http://127.0.0.1:8785/api/health');if(r.ok){window.location.replace('http://127.0.0.1:8785/');return;}}catch(e){}"
            + "  setTimeout(waitReady, 450);"
            + "}"
            + "waitReady();"
            + "</script></body></html>";
        webView.loadDataWithBaseURL("http://127.0.0.1:8785/", bootHtml, "text/html", "UTF-8", null);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == FILE_CHOOSER_REQ) {
            if (filePathCallback != null) {
                Uri[] results = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
            }
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
