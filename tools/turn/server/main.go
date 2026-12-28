// Local integration fixture. Both peers must use relay-only ICE policy.
package main

import (
	"bufio"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"fmt"
	"io"
	"math/big"
	"net"
	"os"
	"time"

	"github.com/pion/logging"
	"github.com/pion/turn/v5"
)

const host = "127.0.0.1"
const realm = "dotbridge-test.localhost"

func localPeer(_ net.Addr, ip net.IP) bool {
	return ip.Equal(net.ParseIP(host))
}

// Nothing is installed or written to disk. Only the public CA certificate
// crosses the parent process pipe. Every invocation creates a fresh key pair.
func temporaryTLS() (*tls.Config, []byte) {
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		panic(err)
	}
	ca := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "DotBridge ephemeral test CA"},
		NotBefore:             time.Now().Add(-time.Minute),
		NotAfter:              time.Now().Add(20 * time.Minute),
		IsCA:                  true,
		BasicConstraintsValid: true,
		MaxPathLenZero:        true,
		KeyUsage:              x509.KeyUsageCertSign,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, ca, ca, &caKey.PublicKey, caKey)
	if err != nil {
		panic(err)
	}
	issuer, err := x509.ParseCertificate(caDER)
	if err != nil {
		panic(err)
	}
	serverKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		panic(err)
	}
	leaf := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: "localhost"},
		NotBefore:    ca.NotBefore,
		NotAfter:     ca.NotAfter,
		IPAddresses:  []net.IP{net.ParseIP(host)},
		DNSNames:     []string{"localhost"},
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	certDER, err := x509.CreateCertificate(rand.Reader, leaf, issuer, &serverKey.PublicKey, caKey)
	if err != nil {
		panic(err)
	}
	return &tls.Config{
		MinVersion:   tls.VersionTLS12,
		Certificates: []tls.Certificate{{Certificate: [][]byte{certDER}, PrivateKey: serverKey}},
	}, caDER
}

func main() {
	if len(os.Args) != 2 {
		return
	}
	mode := os.Args[1]
	input := bufio.NewScanner(os.Stdin)
	if !input.Scan() {
		return
	}
	username := input.Text()
	if !input.Scan() || len(input.Text()) < 24 || username == "" {
		return
	}
	key := turn.GenerateAuthKey(username, realm, input.Text())

	generator := &turn.RelayAddressGeneratorStatic{
		RelayAddress: net.ParseIP(host),
		Address:      host,
	}
	config := turn.ServerConfig{
		Realm:         realm,
		LoggerFactory: &logging.DefaultLoggerFactory{Writer: io.Discard},
		AuthHandler: func(r *turn.RequestAttributes) (string, []byte, bool) {
			ip, _, err := net.SplitHostPort(r.SrcAddr.String())
			if err != nil || ip != host || r.Username != username || r.Realm != realm {
				return "", nil, false
			}
			return username, key, true
		},
	}
	var port int
	var caDER []byte
	switch mode {
	case "udp":
		socket, err := net.ListenPacket("udp4", host+":0")
		if err != nil {
			panic(err)
		}
		defer socket.Close()
		config.PacketConnConfigs = []turn.PacketConnConfig{{
			PacketConn:            socket,
			RelayAddressGenerator: generator,
			PermissionHandler:     localPeer,
		}}
		port = socket.LocalAddr().(*net.UDPAddr).Port
	case "tcp", "tls":
		listener, err := net.Listen("tcp4", host+":0")
		if err != nil {
			panic(err)
		}
		defer listener.Close()
		if mode == "tls" {
			cfg, ca := temporaryTLS()
			caDER = ca
			listener = tls.NewListener(listener, cfg)
		}
		config.ListenerConfigs = []turn.ListenerConfig{{
			Listener:              listener,
			RelayAddressGenerator: generator,
			PermissionHandler:     localPeer,
		}}
		port = listener.Addr().(*net.TCPAddr).Port
	default:
		return
	}
	server, err := turn.NewServer(config)
	if err != nil {
		panic(err)
	}
	defer server.Close()
	fmt.Println(port)
	if mode == "tls" {
		fmt.Printf("%x\n", caDER)
	}
	input.Scan() // EOF when the Python parent closes the pipe or exits.
}
