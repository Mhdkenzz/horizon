package dev.horizon.voice;

import android.app.Activity;
import android.content.Intent;
import android.test.InstrumentationTestCase;
import android.view.View;
import android.widget.Button;

public final class MainActivityUiTest extends InstrumentationTestCase {
    private MainActivity activity;

    @Override protected void setUp() throws Exception {
        super.setUp();
        Intent intent = new Intent(getInstrumentation().getTargetContext(), MainActivity.class);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        Activity launched = getInstrumentation().startActivitySync(intent);
        activity = (MainActivity) launched;
    }

    @Override protected void tearDown() throws Exception {
        if (activity != null) getInstrumentation().runOnMainSync(() -> activity.finish());
        super.tearDown();
    }

    public void testRouteCardsSelectDestination() throws Exception {
        int openRouterId = activity.getResources().getIdentifier("route_openrouter", "id", activity.getPackageName());
        int borisId = activity.getResources().getIdentifier("route_boris", "id", activity.getPackageName());
        assertTrue("OpenRouter route card should be present", openRouterId != 0);
        assertTrue("Boris route card should be present", borisId != 0);
        View openRouter = activity.findViewById(openRouterId);
        View boris = activity.findViewById(borisId);
        assertNotNull(openRouter);
        assertNotNull(boris);
        assertTrue("OpenRouter should be the initial route", openRouter.isSelected());
        getInstrumentation().runOnMainSync(boris::performClick);
        assertTrue("The tapped route should become selected", boris.isSelected());
        assertFalse("The previous route should be deselected", openRouter.isSelected());
    }

    public void testSetupPanelCanBeOpenedAndClosed() throws Exception {
        int toggleId = activity.getResources().getIdentifier("setup_toggle", "id", activity.getPackageName());
        int panelId = activity.getResources().getIdentifier("setup_panel", "id", activity.getPackageName());
        assertTrue("Setup toggle should be present", toggleId != 0);
        assertTrue("Setup panel should be present", panelId != 0);
        Button toggle = activity.findViewById(toggleId);
        View panel = activity.findViewById(panelId);
        assertNotNull(toggle);
        assertNotNull(panel);
        assertEquals(View.GONE, panel.getVisibility());
        getInstrumentation().runOnMainSync(toggle::performClick);
        assertEquals(View.VISIBLE, panel.getVisibility());
        getInstrumentation().runOnMainSync(toggle::performClick);
        assertEquals(View.GONE, panel.getVisibility());
    }
}
