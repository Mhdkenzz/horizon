package dev.horizon.voice;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.nio.charset.StandardCharsets;
import java.security.Key;
import java.security.KeyStore;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.spec.GCMParameterSpec;

/** Encrypts credentials at rest with a non-exportable Android Keystore key. */
final class SecretStore {
    private static final String KEY_ALIAS = "horizon.voice.credentials.v1";
    // Each look at the Keystore is a call to another process, so the handle to the key is kept.
    private static Key savedKey;
    private final SharedPreferences prefs;
    private final Key key;

    SecretStore(Context context) throws Exception {
        prefs = context.getSharedPreferences("encrypted_credentials", Context.MODE_PRIVATE);
        key = key();
    }

    private static synchronized Key key() throws Exception {
        if (savedKey != null) return savedKey;
        KeyStore keyStore = KeyStore.getInstance("AndroidKeyStore");
        keyStore.load(null);
        if (!keyStore.containsAlias(KEY_ALIAS)) {
            KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
            generator.init(new KeyGenParameterSpec.Builder(KEY_ALIAS,
                    KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build());
            generator.generateKey();
        }
        savedKey = keyStore.getKey(KEY_ALIAS, null);
        return savedKey;
    }

    synchronized void put(String name, String value) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key);
        byte[] encrypted = cipher.doFinal(value.getBytes(StandardCharsets.UTF_8));
        boolean committed = prefs.edit()
                .putString(name + ".iv", Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP))
                .putString(name + ".value", Base64.encodeToString(encrypted, Base64.NO_WRAP))
                .commit();
        if (!committed) throw new IllegalStateException("Encrypted credentials could not be written to device storage.");
        if (!value.equals(get(name))) {
            remove(name);
            throw new IllegalStateException("Saved credential could not be verified on this phone.");
        }
    }

    synchronized String get(String name) throws Exception {
        String iv = prefs.getString(name + ".iv", null);
        String value = prefs.getString(name + ".value", null);
        if (iv == null || value == null) return "";
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key,
                new GCMParameterSpec(128, Base64.decode(iv, Base64.NO_WRAP)));
        return new String(cipher.doFinal(Base64.decode(value, Base64.NO_WRAP)), StandardCharsets.UTF_8);
    }

    synchronized void remove(String name) {
        prefs.edit().remove(name + ".iv").remove(name + ".value").apply();
    }
}
