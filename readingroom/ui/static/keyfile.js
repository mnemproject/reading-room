// The encrypted identity backup file — made and opened IN THE BROWSER, with WebCrypto.
//
// The password never leaves this page: it is stretched here (PBKDF2-SHA256, 600 000 rounds, a random salt) into
// an AES-256-GCM key, and only the ciphertext is saved, to wherever the person picks (a pen drive, say). The file
// carries BOTH keys — the recovery words (12 or 24) and the X25519 enc private key — so it also brings back an older identity
// whose enc key was not made from its words. A BORN-POST-QUANTUM-NATIVE identity's file (build plan N5) carries its 24 PQ
// words too, inside the ciphertext: they are the only source of its enc key. Its header says so (`pq: true`, bound into
// the tag like every header field), so a file that claims to carry them and does not, or the reverse, does not open. The public header (format, archive, label, address, enc public key,
// the KDF and cipher parameters) is bound into the AES-GCM tag as additional data: a file whose header was
// edited does not open, any more than one whose ciphertext was.
//
// Shared by the page (window.mnemKeyfile) and by the tests (node: module.exports).
(function (root) {
  'use strict';
  var FORMAT = 'mnem-identity-backup';
  var VERSION = 1;
  var ITERATIONS = 600000;
  var MIN_ITERATIONS = 100000;      // a file asking for fewer is refused: no downgrade by editing the header
  var MAX_ITERATIONS = 10000000;    // nor a header that would hang the page
  var MIN_PASSWORD = 10;

  function subtle() {
    var c = (typeof globalThis !== 'undefined' && globalThis.crypto) || root.crypto;
    if (!c || !c.subtle) throw new Error('this browser has no WebCrypto — open the room at http://127.0.0.1');
    return c;
  }
  function b64(bytes) {
    var s = '';
    var u = new Uint8Array(bytes);
    for (var i = 0; i < u.length; i++) s += String.fromCharCode(u[i]);
    return btoa(s);
  }
  function unb64(text) {
    var s = atob(String(text || ''));
    var u = new Uint8Array(s.length);
    for (var i = 0; i < s.length; i++) u[i] = s.charCodeAt(i);
    return u;
  }
  // the additional data: every header field, in one fixed order, so no field can change unseen
  function aad(h) {
    var fields = [
      h.format, h.version, h.archive, h.label, h.address, h.enc_public_hex, h.created_at,
      h.kdf.name, h.kdf.hash, h.kdf.iterations, h.kdf.salt, h.cipher.name, h.cipher.iv];
    if (h.pq === true) fields.push('pq');      // N5: only a PQ file adds it, so an older file's tag is unchanged
    return new TextEncoder().encode(JSON.stringify(fields));
  }
  function deriveKey(password, salt, iterations) {
    var c = subtle();
    return c.subtle.importKey('raw', new TextEncoder().encode(password), 'PBKDF2', false, ['deriveKey'])
      .then(function (base) {
        return c.subtle.deriveKey({ name: 'PBKDF2', hash: 'SHA-256', salt: salt, iterations: iterations },
                                  base, { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
      });
  }

  // material: {archive, label, address, enc_public_hex, sr25519_mnemonic, enc_private_hex} → the file (an object)
  function encrypt(material, password, opts) {
    opts = opts || {};
    if (!password || String(password).length < MIN_PASSWORD) {
      return Promise.reject(new Error('use a password of at least ' + MIN_PASSWORD + ' characters'));
    }
    // an identity held in a browser extension has no words here (the extension backs up its own key): its file
    // carries the encryption key the room generated for it, which opens everything sealed to this identity
    var extension = material && material.signer === 'extension';
    if (!material || !(material.sr25519_mnemonic || extension) || !material.enc_private_hex || !material.address) {
      return Promise.reject(new Error('nothing to back up'));
    }
    var c = subtle();
    var salt = c.getRandomValues(new Uint8Array(16));
    var iv = c.getRandomValues(new Uint8Array(12));
    var header = {
      format: FORMAT, version: VERSION, archive: String(material.archive || ''), label: String(material.label || ''),
      address: String(material.address), enc_public_hex: String(material.enc_public_hex || ''),
      created_at: opts.created_at || new Date().toISOString().replace(/\.\d+Z$/, 'Z'),
      kdf: { name: 'PBKDF2', hash: 'SHA-256', iterations: ITERATIONS, salt: b64(salt) },
      cipher: { name: 'AES-GCM', iv: b64(iv) }
    };
    if (extension) header.signer = 'extension';
    var inner = { sr25519_mnemonic: material.sr25519_mnemonic, enc_private_hex: material.enc_private_hex };
    if (material.pq_mnemonic) { header.pq = true; inner.pq_mnemonic = material.pq_mnemonic; }
    else if (material.born_native) {
      return Promise.reject(new Error('this identity\'s PQ words are missing, so a file would not back it up'));
    }
    // its person said there never was a second phrase: the file says it again wherever it is opened. Inside, so the header is as it was
    if (material.one_phrase === true && !material.pq_mnemonic) inner.one_phrase = true;
    var plain = new TextEncoder().encode(JSON.stringify(inner));
    return deriveKey(String(password), salt, ITERATIONS).then(function (key) {
      return c.subtle.encrypt({ name: 'AES-GCM', iv: iv, additionalData: aad(header) }, key, plain);
    }).then(function (ct) {
      plain.fill(0);
      var out = JSON.parse(JSON.stringify(header));
      out.ciphertext = b64(ct);
      return out;
    });
  }

  // the file (an object or its JSON text) + the password → {address, enc_public_hex, archive, label,
  // sr25519_mnemonic, enc_private_hex}. A wrong password and an edited file fail the same way: they do not open.
  function decrypt(file, password) {
    var f;
    try { f = typeof file === 'string' ? JSON.parse(file) : file; } catch (e) {
      return Promise.reject(new Error('that is not a mnem identity backup file'));
    }
    if (!f || f.format !== FORMAT || f.version !== VERSION || !f.kdf || !f.cipher || !f.ciphertext) {
      return Promise.reject(new Error('that is not a mnem identity backup file'));
    }
    var it = f.kdf.iterations;
    if (f.kdf.name !== 'PBKDF2' || f.kdf.hash !== 'SHA-256' || f.cipher.name !== 'AES-GCM' ||
        typeof it !== 'number' || it < MIN_ITERATIONS || it > MAX_ITERATIONS) {
      return Promise.reject(new Error('this backup file asks for settings the room does not accept'));
    }
    var c = subtle();
    return deriveKey(String(password || ''), unb64(f.kdf.salt), it).then(function (key) {
      return c.subtle.decrypt({ name: 'AES-GCM', iv: unb64(f.cipher.iv), additionalData: aad(f) }, key,
                              unb64(f.ciphertext));
    }).then(function (pt) {
      var inner = JSON.parse(new TextDecoder().decode(pt));
      var out = { archive: f.archive, label: f.label, address: f.address, enc_public_hex: f.enc_public_hex,
                  sr25519_mnemonic: inner.sr25519_mnemonic, enc_private_hex: inner.enc_private_hex };
      if (inner.one_phrase === true) out.one_phrase = true;
      if (f.pq === true) {
        if (!inner.pq_mnemonic) throw new Error('the password is wrong, or the file was changed — it does not open');
        out.pq_mnemonic = inner.pq_mnemonic; out.pq = true;
      }
      return out;
    }, function () {
      throw new Error('the password is wrong, or the file was changed — it does not open');
    });
  }

  // WHAT GOES TO THE ROOM. Confirming a saved file sends its PUBLIC fingerprint only; importing one sends the
  // keys it opened to (to be checked and written into the vault) — never the password, never the file itself.
  function confirmFields(file, filename) {
    var out = { filename: String(filename || ''), address: file.address, enc_public_hex: file.enc_public_hex };
    if (file.pq === true) out.pq = '1';      // the file carries the PQ words (N5): a born-native identity's ack needs it
    return out;
  }
  function restoreFields(material) {
    if (!material.sr25519_mnemonic) {
      // a backup of an identity held in a browser extension carries no words: it is restored by adding the
      // identity from the extension again, then this file's encryption key (not built yet)
      throw new Error('this backup is of an identity held in a browser extension; restoring it from the file is ' +
                      'not built yet — keep the file safe');
    }
    var out = { words: material.sr25519_mnemonic, enc_private_hex: material.enc_private_hex };
    if (material.pq_mnemonic) out.pq_words = material.pq_mnemonic;     // both phrases: a born-native identity (N5)
    else if (material.one_phrase === true) out.one_phrase = '1';
    return out;
  }
  function suggestedName(material) {
    var slug = String(material.label || 'identity').toLowerCase().replace(/[^a-z0-9_-]+/g, '-');
    return 'mnem-' + String(material.archive || 'archive').replace(/[^A-Za-z0-9_.-]+/g, '-') + '-' + slug +
           '--' + String(material.address || '').slice(0, 8).toLowerCase() + '.backup.json';
  }

  var api = { FORMAT: FORMAT, VERSION: VERSION, ITERATIONS: ITERATIONS, MIN_PASSWORD: MIN_PASSWORD,
              encrypt: encrypt, decrypt: decrypt, confirmFields: confirmFields, restoreFields: restoreFields,
              suggestedName: suggestedName };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.mnemKeyfile = api;
})(typeof window !== 'undefined' ? window : this);
