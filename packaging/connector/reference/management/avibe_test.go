// Run with the unmodified upstream packages only.
package management

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/google/uuid"
)

func TestReferencePing(t *testing.T) {
	t.Parallel()
	m := New("management.argotunnel.com", false, "127.0.0.1:1", uuid.Nil, "test", &noopLogger, nil)
	request := httptest.NewRequest(http.MethodGet, managementHostname+"/ping?access_token="+validToken, nil)
	w := httptest.NewRecorder()
	w.Code = 0
	m.ServeHTTP(w, request)
	if w.Code != http.StatusOK {
		t.Fatal("expected a successful ping", w.Code)
	}
}
