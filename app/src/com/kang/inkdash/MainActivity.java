package com.kang.inkdash;

import android.app.Activity;
import android.content.SharedPreferences;
import android.os.Bundle;
import android.view.View;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;

public class MainActivity extends Activity implements View.OnClickListener {

    private View setupPanel;
    private View dashPanel;
    private WebView webView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);
        setupPanel = findViewById(R.id.setup_panel);
        dashPanel = findViewById(R.id.dash_panel);
        webView = findViewById(R.id.webview);

        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);
        ws.setTextZoom(100);
        webView.setWebViewClient(new InkWebViewClient());

        findViewById(R.id.save_btn).setOnClickListener(this);
        findViewById(R.id.config_btn).setOnClickListener(this);
        findViewById(R.id.refresh_btn).setOnClickListener(this);
    }

    @Override
    public void onClick(View v) {
        int id = v.getId();
        if (id == R.id.save_btn) {
            saveConfig();
        } else if (id == R.id.config_btn) {
            showSetup(true);
        } else if (id == R.id.refresh_btn) {
            webView.reload();
        }
    }

    private class InkWebViewClient extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, String url) {
            view.loadUrl(url);
            return true;
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        webView.onResume();
        SharedPreferences sp = getSharedPreferences("inkdash", MODE_PRIVATE);
        boolean configured = !sp.getString("host", "").isEmpty();
        showSetup(!configured);
        if (configured) {
            loadDash(sp);
        }
    }

    @Override
    protected void onPause() {
        webView.onPause();
        super.onPause();
    }

    private void loadDash(SharedPreferences sp) {
        String url = "http://" + sp.getString("host", "") + ":" + sp.getInt("port", 7788)
                + "/?t=" + android.net.Uri.encode(sp.getString("token", ""));
        webView.loadUrl(url);
    }

    private void showSetup(boolean show) {
        setupPanel.setVisibility(show ? View.VISIBLE : View.GONE);
        dashPanel.setVisibility(show ? View.GONE : View.VISIBLE);
        if (show) {
            SharedPreferences sp = getSharedPreferences("inkdash", MODE_PRIVATE);
            ((EditText) findViewById(R.id.host_input)).setText(sp.getString("host", ""));
            ((EditText) findViewById(R.id.port_input)).setText(String.valueOf(sp.getInt("port", 7788)));
            ((EditText) findViewById(R.id.token_input)).setText(sp.getString("token", ""));
        }
    }

    private void saveConfig() {
        String host = ((EditText) findViewById(R.id.host_input)).getText().toString().trim();
        String portStr = ((EditText) findViewById(R.id.port_input)).getText().toString().trim();
        String token = ((EditText) findViewById(R.id.token_input)).getText().toString().trim();
        if (host.isEmpty()) {
            ((TextView) findViewById(R.id.setup_hint)).setText("请先填写电脑 IP（电脑上执行 inkdashd.py show 查看）");
            return;
        }
        int port = 7788;
        try {
            port = Integer.parseInt(portStr);
        } catch (NumberFormatException ignored) {
        }
        SharedPreferences sp = getSharedPreferences("inkdash", MODE_PRIVATE);
        sp.edit()
                .putString("host", host)
                .putInt("port", port)
                .putString("token", token)
                .apply();
        showSetup(false);
        loadDash(sp);
    }
}
