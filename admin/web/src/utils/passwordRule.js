export function usePasswordRule() {
  return {
    pwdChrType: '0',
    infoPwdValidator: [
      {
        validator: (_, value) =>
          !value ||
          (Array.from(value.normalize('NFC')).length >= 15 &&
            Array.from(value.normalize('NFC')).length <= 128)
            ? Promise.resolve()
            : Promise.reject(new Error('密码长度须为 15 至 128 个字符')),
      },
    ],
  }
}
