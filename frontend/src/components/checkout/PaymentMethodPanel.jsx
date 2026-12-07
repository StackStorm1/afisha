import { useState } from 'react';
import styles from './PaymentMethodPanel.module.css';

function CardIcon() {
  return (
    <svg
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="square"
      strokeLinejoin="miter"
      aria-hidden="true"
    >
      <rect x="2" y="5" width="20" height="14" />
      <line x1="2" y1="10" x2="22" y2="10" />
      <line x1="6" y1="15" x2="11" y2="15" />
    </svg>
  );
}

function SbpIcon() {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <polygon points="12,2 20,7 12,12 4,7" fill="#5B57E0" />
      <polygon points="4,7 12,12 12,22 4,17" fill="#2E9E6B" />
      <polygon points="20,7 20,17 12,22 12,12" fill="#F0B060" />
    </svg>
  );
}

function LockIcon() {
  return (
    <svg
      width="13"
      height="13"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="square"
      aria-hidden="true"
    >
      <rect x="4" y="11" width="16" height="10" />
      <path d="M8 11V7a4 4 0 0 1 8 0v4" />
    </svg>
  );
}

export function formatCardNumber(raw) {
  const digits = raw.replace(/\D/g, '').slice(0, 16);
  return digits.replace(/(\d{4})(?=\d)/g, '$1 ');
}

export function formatExpiry(raw) {
  const digits = raw.replace(/\D/g, '').slice(0, 4);
  if (digits.length <= 2) return digits;
  return `${digits.slice(0, 2)}/${digits.slice(2)}`;
}

export function validateNewCard({ number, expiry, cvc }) {
  const digits = number.replace(/\D/g, '');
  if (digits.length < 16) return 'Введите 16-значный номер карты';
  const expMatch = expiry.match(/^(\d{2})\/(\d{2})$/);
  if (!expMatch) return 'Укажите срок действия в формате ММ/ГГ';
  const month = Number(expMatch[1]);
  if (month < 1 || month > 12) return 'Некорректный месяц срока действия';
  if (cvc.replace(/\D/g, '').length < 3) return 'Введите 3 цифры CVC';
  return null;
}

export default function PaymentMethodPanel({
  method,
  onMethodChange,
  cardMode,
  onCardModeChange,
  cardValues,
  onCardValuesChange,
  validationError,
}) {
  const [cvcFocused, setCvcFocused] = useState(false);

  return (
    <div className={styles.root}>
      <div className={styles.label}>Способ оплаты</div>
      <div className={styles.methods} role="radiogroup" aria-label="Способ оплаты">
        <button
          type="button"
          role="radio"
          aria-checked={method === 'card'}
          className={`${styles.methodBtn} ${method === 'card' ? styles.methodActive : ''}`}
          onClick={() => onMethodChange('card')}
        >
          <CardIcon />
          <span>Карта</span>
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={method === 'sbp'}
          className={`${styles.methodBtn} ${method === 'sbp' ? styles.methodActive : ''}`}
          onClick={() => onMethodChange('sbp')}
        >
          <SbpIcon />
          <span>СБП</span>
        </button>
      </div>

      {method === 'card' ? (
        <div className={styles.cardSection}>
          <div className={styles.cardChoices}>
            <button
              type="button"
              className={`${styles.choiceBtn} ${cardMode === 'saved' ? styles.choiceActive : ''}`}
              aria-pressed={cardMode === 'saved'}
              onClick={() => onCardModeChange('saved')}
            >
              <span className={styles.choiceMain}>
                <span className={styles.cardBrand}>МИР</span>
                <span className={styles.cardMask}>•••• 4242</span>
              </span>
              <span className={styles.cardExp}>12/28</span>
            </button>
            <button
              type="button"
              className={`${styles.choiceBtn} ${cardMode === 'new' ? styles.choiceActive : ''}`}
              aria-pressed={cardMode === 'new'}
              onClick={() => onCardModeChange('new')}
            >
              <span>Новая карта</span>
            </button>
          </div>

          {cardMode === 'new' && (
            <div className={styles.fields}>
              <div className={styles.field}>
                <label htmlFor="checkout-card-number" className={styles.fieldLabel}>
                  Номер карты
                </label>
                <input
                  id="checkout-card-number"
                  type="text"
                  inputMode="numeric"
                  autoComplete="cc-number"
                  placeholder="0000 0000 0000 0000"
                  className={styles.input}
                  value={cardValues.number}
                  onChange={(e) =>
                    onCardValuesChange({
                      ...cardValues,
                      number: formatCardNumber(e.target.value),
                    })
                  }
                />
              </div>
              <div className={styles.fieldRow}>
                <div className={styles.field}>
                  <label htmlFor="checkout-card-expiry" className={styles.fieldLabel}>
                    Срок
                  </label>
                  <input
                    id="checkout-card-expiry"
                    type="text"
                    inputMode="numeric"
                    autoComplete="cc-exp"
                    placeholder="ММ/ГГ"
                    className={styles.input}
                    value={cardValues.expiry}
                    onChange={(e) =>
                      onCardValuesChange({
                        ...cardValues,
                        expiry: formatExpiry(e.target.value),
                      })
                    }
                  />
                </div>
                <div className={styles.field}>
                  <label htmlFor="checkout-card-cvc" className={styles.fieldLabel}>
                    CVC
                  </label>
                  <input
                    id="checkout-card-cvc"
                    type={cvcFocused ? 'text' : 'password'}
                    inputMode="numeric"
                    autoComplete="cc-csc"
                    placeholder="•••"
                    maxLength={3}
                    className={styles.input}
                    value={cardValues.cvc}
                    onFocus={() => setCvcFocused(true)}
                    onBlur={() => setCvcFocused(false)}
                    onChange={(e) =>
                      onCardValuesChange({
                        ...cardValues,
                        cvc: e.target.value.replace(/\D/g, '').slice(0, 3),
                      })
                    }
                  />
                </div>
              </div>
              {validationError && (
                <p className={styles.validationError} role="alert">
                  {validationError}
                </p>
              )}
            </div>
          )}
        </div>
      ) : (
        <div className={styles.sbpBox}>
          <SbpIcon />
          <div className={styles.sbpText}>
            <strong>Система быстрых платежей</strong>
            <span>Оплата по QR-коду или в приложении банка без комиссии.</span>
          </div>
        </div>
      )}
    </div>
  );
}

export function SecurityNote() {
  return (
    <p className={styles.securityNote}>
      <LockIcon />
      <span>Защищённое соединение · Билеты придут на почту сразу после оплаты</span>
    </p>
  );
}
