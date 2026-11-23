// Bounded command de-duplication.
//
// The gateway publishes commands at QoS 1, which guarantees *at least* once
// delivery -- a redelivery after a lost PUBACK is normal, not an error. Acting
// twice on one command is visible to the user (a toggle that undoes itself, a
// motor pulsed twice), so every command carries a unique command_id and the
// device remembers the ids it has already applied.
//
// A ring of fixed size, not a growing set: this runs on a microcontroller with
// no heap headroom to spare, and a command old enough to have fallen out of a
// 32-entry ring is old enough that the gateway has long since given up on it.
//
// Mirrors contracts/homepilot_contracts/dedup.py (CommandDeduper), whose
// doctests pin the same behaviour.
#pragma once

#include <Arduino.h>

namespace homepilot {

template <size_t N = 32>
class CommandDeduper {
 public:
  // True when this id has not been seen before (and records it).
  // False when it is a duplicate -- the caller must ack "duplicate" and NOT
  // touch the hardware.
  bool admit(const char* commandId) {
    if (commandId == nullptr || *commandId == '\0') {
      // An id-less command cannot be de-duplicated. Admitting it is the lesser
      // evil: refusing would make the device unreachable to a buggy publisher,
      // while a double-apply is bounded by the command's own idempotence
      // (set_light on twice leaves the light on).
      return true;
    }
    if (seen(commandId)) {
      return false;
    }
    strlcpy(ring_[head_], commandId, kIdLen);
    head_ = (head_ + 1) % N;
    if (count_ < N) {
      count_++;
    }
    return true;
  }

  bool seen(const char* commandId) const {
    for (size_t i = 0; i < count_; i++) {
      if (strncmp(ring_[i], commandId, kIdLen) == 0) {
        return true;
      }
    }
    return false;
  }

  size_t size() const { return count_; }
  size_t capacity() const { return N; }

  void clear() {
    head_ = 0;
    count_ = 0;
    for (size_t i = 0; i < N; i++) {
      ring_[i][0] = '\0';
    }
  }

 private:
  // A uuid4 hex string is 32 chars; 40 leaves room for a prefixed id.
  static constexpr size_t kIdLen = 40;
  char ring_[N][kIdLen] = {};
  size_t head_ = 0;
  size_t count_ = 0;
};

}  // namespace homepilot
