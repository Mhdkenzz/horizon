package dev.horizon.voice;

import android.app.Dialog;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.HorizontalScrollView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

/** Makes a new channel, or changes or deletes one. */
final class ArcChannelEditor extends Dialog {
    private final MainActivity app;
    private final ArcChannels.Channel channel;
    private final LinearLayout icons;
    private final TextView problem;
    private final Button save;
    private Button delete;
    private String icon;
    private boolean confirmed;

    /** @param channel the one to change, or null for a new one */
    ArcChannelEditor(MainActivity app, ArcChannels.Channel channel) {
        super(app, android.R.style.Theme_Material_Dialog_NoActionBar);
        this.app = app;
        this.channel = channel;
        icon = channel == null ? ArcChannels.ICONS.keySet().iterator().next() : channel.icon;

        LinearLayout form = new LinearLayout(app);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setPadding(app.dp(20), app.dp(16), app.dp(20), app.dp(20));
        form.addView(app.section(channel == null ? "New channel" : "Edit channel"));
        EditText name = app.field("Name", false);
        name.setId(R.id.channel_name);
        name.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        form.addView(name);
        EditText about = app.field("What it's about (optional)", false);
        about.setId(R.id.channel_about);
        about.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        form.addView(about);
        if (channel != null) {
            name.setText(channel.name);
            about.setText(channel.about);
        }
        icons = new LinearLayout(app);
        for (String choice : ArcChannels.ICONS.keySet()) {
            Button pick = app.iconButton(choice, ArcChannels.ICONS.get(choice), app.ui.onSurface);
            pick.setOnClickListener(v -> {
                icon = choice;
                showIcon();
            });
            LinearLayout.LayoutParams size = new LinearLayout.LayoutParams(app.dp(48), app.dp(48));
            size.setMarginEnd(app.dp(6));
            icons.addView(pick, size);
        }
        HorizontalScrollView strip = new HorizontalScrollView(app);
        strip.setHorizontalScrollBarEnabled(false);
        strip.setHorizontalFadingEdgeEnabled(true);
        strip.addView(icons);
        form.addView(strip);
        showIcon();
        problem = new TextView(app);
        problem.setTextColor(app.ui.error);
        problem.setPadding(0, app.dp(10), 0, 0);
        problem.setVisibility(View.GONE);
        problem.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        form.addView(problem);

        LinearLayout actions = new LinearLayout(app);
        actions.setGravity(Gravity.END);
        actions.setPadding(0, app.dp(18), 0, 0);
        if (channel != null) {
            delete = app.button("Delete");
            delete.setId(R.id.delete_channel);
            delete.setTextColor(app.ui.error);
            delete.setOnClickListener(v -> delete());
            actions.addView(delete);
            actions.addView(new View(app), new LinearLayout.LayoutParams(0, 1, 1));
        }
        Button cancel = app.button("Cancel");
        cancel.setOnClickListener(v -> dismiss());
        actions.addView(cancel);
        save = app.button(channel == null ? "Create" : "Save");
        save.setId(R.id.save_channel);
        app.stylePrimaryButton(save);
        save.setOnClickListener(v -> save(name.getText().toString(), about.getText().toString()));
        LinearLayout.LayoutParams saveSize = new LinearLayout.LayoutParams(-2, -2);
        saveSize.setMarginStart(app.dp(8));
        actions.addView(save, saveSize);
        form.addView(actions);
        ScrollView scroll = new ScrollView(app);
        scroll.setBackground(app.outlined(app.ui.secondaryContainer, 28, app.ui.outline));
        scroll.addView(form);
        setContentView(scroll);
        Window window = getWindow();
        window.setBackgroundDrawable(new ColorDrawable(Color.TRANSPARENT));
        window.setLayout(Math.min(app.getResources().getDisplayMetrics().widthPixels - app.dp(32), app.dp(420)),
                WindowManager.LayoutParams.WRAP_CONTENT);
        if (channel == null) {
            name.requestFocus();
            window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_VISIBLE);
        }
    }

    private void showIcon() {
        int at = 0;
        for (String choice : ArcChannels.ICONS.keySet()) {
            View pick = icons.getChildAt(at++);
            boolean chosen = choice.equals(icon);
            pick.setSelected(chosen);
            pick.setBackground(chosen ? app.outlined(app.ui.wakeActive, 24, app.ui.primary) : app.rippleBackground(0, 24));
        }
    }

    private void save(String name, String about) {
        change(() -> {
            if (channel != null) ArcChannels.update(app, channel.id, name, about, icon);
            else ArcChannels.open(app, ArcChannels.create(app, name, about, icon).id);
        });
    }

    private void delete() {
        if (confirmed) { change(() -> ArcChannels.delete(app, channel.id)); return; }
        confirmed = true;
        delete.setText("Delete for good");
        say("This also deletes every message in " + channel.name + ". It can't be undone.");
    }

    private void change(Runnable work) {
        save.setEnabled(false);
        app.background(work, failure -> {
            save.setEnabled(true);
            if (failure != null) { say(failure); return; }
            if (isShowing()) dismiss();
            if (channel == null) app.closeDrawer();
        });
    }

    private void say(String text) {
        problem.setText(text);
        problem.setVisibility(View.VISIBLE);
    }
}
